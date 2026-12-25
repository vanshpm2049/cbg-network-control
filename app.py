import math
import time
from io import BytesIO
from pathlib import Path

import folium
import pandas as pd
import plotly.express as px
import requests
import streamlit as st
from folium.plugins import Fullscreen, HeatMap, MarkerCluster, MeasureControl, MiniMap
from streamlit_folium import st_folium

_v = tuple(int(x) for x in st.__version__.split(".")[:2] if x.isdigit())
W = {"width": "stretch"} if _v >= (1, 52) else {"use_container_width": True}

st.set_page_config(page_title="CBG Network Control", page_icon="🔥", layout="wide")

DATA = Path(__file__).parent / "data" / "plants.csv"
COLS = ["name", "lat", "lon", "capacity_tpd", "status", "radius_km"]
STATUS = {"Operational": "#f0a62b", "Under construction": "#4aa3ff", "Planned": "#a78bfa"}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]
KINDS = {"Villages": "village", "Hamlets": "hamlet", "Towns": "town", "Suburbs": "suburb"}

st.markdown(
    """
<style>
@import url('https://fonts.googleapis.com/css2?family=Schibsted+Grotesk:wght@400;500;700&display=swap');
html, body, [class*="css"] {font-family:'Schibsted Grotesk',sans-serif;}
.block-container {padding-top:1.4rem; max-width:1500px;}
div[data-testid="stMetric"] {background:#15211c; border:1px solid #26362f; border-left:4px solid #f0a62b;
  padding:12px 16px; border-radius:6px;}
div[data-testid="stMetricValue"] {font-size:1.7rem;}
h1 {font-size:1.9rem !important; margin-bottom:0;}
.sub {color:#98a8a0; margin:0 0 14px 0;}
button[data-baseweb="tab"] {font-size:0.95rem;}
</style>
""",
    unsafe_allow_html=True,
)


# ---------- data ----------
def clean(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    for c in COLS:
        if c not in df:
            df[c] = None
    df = df[COLS]
    for c in ["lat", "lon", "capacity_tpd", "radius_km"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["name", "lat", "lon"])
    df = df[df.lat.between(-90, 90) & df.lon.between(-180, 180)]
    df["name"] = df["name"].astype(str).str.strip()
    df["status"] = df["status"].where(df["status"].isin(STATUS), "Operational")
    df["capacity_tpd"] = df["capacity_tpd"].fillna(0)
    return df.drop_duplicates("name").reset_index(drop=True)


def from_excel(xl: pd.ExcelFile, sheet: str) -> pd.DataFrame:
    raw = xl.parse(sheet, header=None)
    hdr = next((i for i in range(min(len(raw), 15))
                if any(str(c).strip().lower().startswith("lat") for c in raw.iloc[i])), None)
    if hdr is None:
        raise ValueError(f"No header row with a latitude column found on sheet '{sheet}'.")
    df = raw.iloc[hdr + 1:].copy()
    df.columns = [str(c).strip().lower() for c in raw.iloc[hdr]]

    def col(*keys):
        for k in keys:
            for c in df.columns:
                if c == k or c.startswith(k):
                    return df[c]
        return None

    nm, la, lo = col("name", "project", "plant", "site"), col("latitude", "lat"), col("longitude", "lon", "lng")
    if nm is None or la is None or lo is None:
        raise ValueError("Sheet needs columns for name (or project), latitude and longitude.")
    def num(x):
        return pd.to_numeric(x.astype(str).str.extract(r"(-?\d+(?:\.\d+)?)")[0], errors="coerce")

    out = pd.DataFrame({"name": nm, "lat": num(la), "lon": num(lo)})
    cap, unit = col("capacity_tpd", "capacity"), col("unit")
    out["capacity_tpd"] = pd.to_numeric(cap, errors="coerce") if cap is not None else 0
    if unit is not None:  # only TPD counts as plant capacity (e.g. biochar MT is excluded)
        out.loc[unit.astype(str).str.upper().str.strip() != "TPD", "capacity_tpd"] = 0
    st_ = col("status")
    out["status"] = st_ if st_ is not None else "Planned"
    rad = col("radius_km", "assessment radius", "radius")
    out["radius_km"] = pd.to_numeric(rad, errors="coerce") if rad is not None else None
    res = clean(out)
    res.attrs["dropped"] = int(out["name"].notna().sum()) - len(res)
    return res


def coord_warnings(df: pd.DataFrame) -> list:
    msgs = []
    if df.attrs.get("dropped", 0) > 0:
        msgs.append(f"{df.attrs['dropped']} row(s) in the sheet were skipped: missing or invalid latitude/longitude, or a duplicate name. "
                    "Check those columns contain plain numbers (e.g. 17.9267).")
    for r in df.itertuples():
        if 68 <= r.lat <= 98 and 6 <= r.lon <= 38:
            msgs.append(f"{r.name}: latitude and longitude look swapped ({r.lat:g}, {r.lon:g}). Latitude must come first (India is roughly 6-38 N, 68-98 E).")
        elif not (6 <= r.lat <= 38 and 68 <= r.lon <= 98):
            msgs.append(f"{r.name}: ({r.lat:g}, {r.lon:g}) is outside India. Check the coordinates.")
    return msgs


def load_plants(url: str | None) -> pd.DataFrame:
    if url:
        return clean(pd.read_csv(url))
    return clean(pd.DataFrame(columns=COLS))


def save_plants(df: pd.DataFrame) -> None:
    DATA.parent.mkdir(exist_ok=True)
    clean(df).to_csv(DATA, index=False)


def hav(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


@st.cache_resource
def place_cache():
    return {}


def overpass(zones, kinds):
    body = "".join(f'node["place"~"^({"|".join(kinds)})$"](around:{int(r * 1000)},{la},{lo});' for la, lo, r in zones)
    q = f"[out:json][timeout:60];({body});out body;"
    err = "no response"
    for _ in range(2):
        for url in OVERPASS:
            try:
                resp = requests.post(url, data={"data": q}, timeout=(5, 70))
                if resp.status_code == 429:
                    err = "429 Too Many Requests: the free village server is busy, wait a minute and retry"
                    continue
                resp.raise_for_status()
                return resp.json()["elements"], None
            except Exception as e:
                err = str(e)[:140]
        time.sleep(4)
    return None, err


def to_int(x):
    try:
        return int(str(x).replace(",", "").split()[0])
    except Exception:
        return None


def collect(sel: pd.DataFrame, kinds: tuple, default_r: float, per_plant: bool, hide_unnamed: bool):
    zones = []
    for p in sel.itertuples():
        r = float(p.radius_km) if per_plant and pd.notna(p.radius_km) and p.radius_km > 0 else default_r
        zones.append((p.name, round(p.lat, 5), round(p.lon, 5), r))
    cols = ["osm_id", "village", "type", "lat", "lon", "population", "plant", "distance_km"]
    key = (tuple(z[1:] for z in zones), kinds)
    cache = place_cache()
    hit = cache.get(key)
    if hit and time.time() - hit[0] < 86400:
        els, err = hit[1], None
    else:
        els, err = overpass([z[1:] for z in zones], kinds)
        if els is not None:
            cache[key] = (time.time(), els)
    if els is None:
        empty = pd.DataFrame(columns=cols)
        return empty, empty, [err]

    rows = []
    for el in els:
        if "lat" not in el:
            continue
        t = el.get("tags", {})
        nm = t.get("name") or t.get("name:en")
        if hide_unnamed and not nm:
            continue
        for pname, la, lo, r in zones:
            d = hav(la, lo, el["lat"], el["lon"])
            if d <= r:
                rows.append(dict(osm_id=el["id"], village=nm or "(unnamed)", type=t.get("place"), lat=el["lat"],
                                 lon=el["lon"], population=to_int(t.get("population")), plant=pname, distance_km=d))
    pairs = pd.DataFrame(rows, columns=cols)
    if pairs.empty:
        return pairs, pairs, []
    pairs = pairs.sort_values("distance_km")
    v = pairs.drop_duplicates("osm_id").rename(columns={"plant": "nearest_plant"})
    v = v.merge(pairs.groupby("osm_id").plant.agg(covered_by="nunique", all_plants=lambda s: ", ".join(sorted(set(s)))), on="osm_id")
    return pairs, v.reset_index(drop=True), []


# ---------- header + sidebar ----------
st.title("CBG network control")
st.markdown('<p class="sub">Plant locations, catchment radius and the villages inside it.</p>', unsafe_allow_html=True)

with st.sidebar:
    st.header("Controls")
    XLSX = DATA.parent / "plants.xlsx"
    src = st.radio("Plant data source", ["Excel file", "Google Sheet (published CSV URL)"])
    plants = clean(pd.DataFrame(columns=COLS))
    if src.startswith("Excel"):
        upx = st.file_uploader("Upload Excel (.xlsx)", type=["xlsx", "xlsm"])
        try:
            if upx is not None:
                xl = pd.ExcelFile(BytesIO(upx.getvalue()))
            elif XLSX.exists():
                xl = pd.ExcelFile(XLSX)
                st.caption(f"Using {XLSX.name} from the data folder. Upload a file to override.")
            else:
                xl = None
                st.info("Upload your Excel file, or save it as data/plants.xlsx next to app.py.")
            if xl is not None:
                names_x = xl.sheet_names
                sheet = st.selectbox("Sheet", names_x, index=names_x.index("Dashboard Import") if "Dashboard Import" in names_x else 0)
                plants = from_excel(xl, sheet)
        except Exception as e:
            st.error(f"Could not read the Excel file: {e}")
    else:
        url = st.text_input("CSV URL", placeholder="Google Sheet > File > Share > Publish to web > CSV")
        if url:
            try:
                plants = load_plants(url)
            except Exception as e:
                st.error(f"Could not read the sheet: {e}")
    editable = False

    st.subheader("Plants")
    status_f = st.multiselect("Status", list(STATUS), default=list(STATUS))
    pool = plants[plants.status.isin(status_f)]
    pick_all = st.checkbox("All plants", value=True)
    names = list(pool.name) if pick_all else st.multiselect("Choose plants", list(pool.name), default=list(pool.name)[:1])
    sel = pool[pool.name.isin(names)]

    st.subheader("Catchment")
    radius = st.slider("Radius (km)", 1, 50, 10)
    per_plant = st.checkbox("Use radius_km from plant table when set", value=True)
    kind_labels = st.multiselect("Place types", list(KINDS), default=["Villages", "Hamlets"])
    hide_unnamed = st.checkbox("Hide unnamed places", value=True)
    show_v = st.checkbox("Show places on map", value=True)
    find = st.button("Find places in radius", type="primary")

    st.subheader("Map")
    base = st.radio("Basemap", ["Street", "Satellite", "Dark"], horizontal=True)
    style = st.radio("Place display", ["Dots", "Clusters", "Heatmap"], horizontal=True)
    rings = st.checkbox("Distance rings", value=True)

for w in coord_warnings(plants):
    st.warning(w)

# ---------- fetch ----------
pairs = villages = pd.DataFrame()
errors: list = []
kinds_t = tuple(KINDS[k] for k in kind_labels)
sig = (tuple(sel.name), tuple(sel.radius_km.fillna(0)), radius, per_plant, kinds_t, hide_unnamed)
if find and show_v and len(sel) and kinds_t:
    with st.spinner("Finding places around the selected plants (up to ~30 s)..."):
        st.session_state["res"] = (sig, collect(sel, kinds_t, radius, per_plant, hide_unnamed))
res = st.session_state.get("res")
if res and res[0] == sig:
    pairs, villages, errors = res[1]
elif show_v and len(sel) and kinds_t:
    st.info("Press **Find places in radius** in the sidebar to load villages for these settings. The map and plants are already shown.")
for e in errors:
    st.warning(f"Could not load places: {e}")


def eff_radius(row):
    return row.radius_km if per_plant and pd.notna(row.radius_km) and row.radius_km > 0 else radius


# ---------- KPIs ----------
nv = len(villages)
pop = int(villages.population.sum()) if nv and villages.population.notna().any() else 0
ov = int((villages.covered_by > 1).sum()) if nv else 0
k = st.columns(5)
k[0].metric("Plants in view", len(sel))
k[1].metric("Capacity (TPD)", f"{sel.capacity_tpd.sum():,.0f}")
k[2].metric("Places in catchment", f"{nv:,}")
k[3].metric("Population (where tagged)", f"{pop:,}")
k[4].metric("Shared by 2+ plants", f"{ov:,}", help="Places inside the catchment of more than one selected plant: feedstock competition.")

tab_map, tab_an, tab_v, tab_proc, tab_reg = st.tabs(["Map", "Analytics", "Places", "Procurement model", "Plant registry"])

# ---------- map ----------
with tab_map:
    m = folium.Map(location=[22.5, 79], zoom_start=5, tiles=None, control_scale=True)
    folium.TileLayer("OpenStreetMap", name="Street", show=base == "Street").add_to(m)
    folium.TileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
                     name="Dark", attr="Tiles &copy; Esri", show=base == "Dark").add_to(m)
    sat = folium.FeatureGroup(name="Satellite", show=base == "Satellite", overlay=False)
    folium.TileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
                     attr="Imagery &copy; Esri").add_to(sat)
    folium.TileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
                     attr="Esri").add_to(sat)
    sat.add_to(m)

    g_plants = folium.FeatureGroup(name="Plants").add_to(m)
    g_rad = folium.FeatureGroup(name="Catchment").add_to(m)
    g_vil = folium.FeatureGroup(name="Places").add_to(m)

    pts = []
    for p in plants.itertuples():
        on = p.name in set(sel.name)
        col = STATUS[p.status]
        r = eff_radius(p)
        glyph = (f'<path d="M17 8 C24 11 25 19 17 25 C9 19 10 11 17 8 Z" fill="{col}"/>' if "biochar" in p.name.lower() else
                 f'<path d="M10.5 21 A6.5 6.5 0 0 1 23.5 21 Z" fill="{col}"/><rect x="10" y="21" width="14" height="2.4" fill="{col}"/>'
                 f'<rect x="20.4" y="10.5" width="2.6" height="5.6" fill="{col}"/>')
        icon = folium.DivIcon(
            html=(f'<svg width="34" height="44" viewBox="0 0 34 44" xmlns="http://www.w3.org/2000/svg" '
                  f'style="opacity:{1 if on else .4};filter:drop-shadow(0 2px 3px rgba(0,0,0,.55))">'
                  f'<path d="M17 43 C17 43 3 27 3 16 A14 14 0 0 1 31 16 C31 27 17 43 17 43 Z" fill="{col}" stroke="#fff" stroke-width="2"/>'
                  f'<circle cx="17" cy="16" r="10" fill="#fff"/>{glyph}</svg>'),
            icon_size=(34, 44), icon_anchor=(17, 43))
        popup = (f"<b>{p.name}</b><br>{p.status}<br>Capacity: {p.capacity_tpd:g} TPD<br>Radius: {r:g} km<br>"
                 f"{p.lat:.5f}, {p.lon:.5f}")
        folium.Marker([p.lat, p.lon], icon=icon, tooltip=p.name, popup=folium.Popup(popup, max_width=260)).add_to(g_plants)
        if on:
            pts.append((p.lat, p.lon, r))
            folium.Circle([p.lat, p.lon], radius=r * 1000, color=col, weight=2, fill=True, fill_opacity=0.07).add_to(g_rad)
            if rings:
                for f in (1 / 3, 2 / 3):
                    folium.Circle([p.lat, p.lon], radius=r * 1000 * f, color=col, weight=1, dash_array="4 6", fill=False,
                                  tooltip=f"{r * f:.1f} km").add_to(g_rad)

    if nv:
        if style == "Heatmap":
            HeatMap([[v.lat, v.lon, (v.population or 500) ** 0.5] for v in villages.itertuples()], radius=18, blur=22).add_to(g_vil)
        else:
            tgt = MarkerCluster().add_to(g_vil) if style == "Clusters" else g_vil
            for v in villages.itertuples():
                shared = v.covered_by > 1
                tip = (f"<b>{v.village}</b> ({v.type})<br>{v.distance_km:.1f} km from {v.nearest_plant}"
                       + (f"<br>Also in range of: {v.all_plants}" if shared else ""))
                folium.CircleMarker([v.lat, v.lon], radius=7 if v.type == "town" else 4, color="#fff", weight=1,
                                    fill=True, fill_color="#ff6b6b" if shared else "#3fc5b6", fill_opacity=0.95,
                                    tooltip=tip).add_to(tgt)

    Fullscreen().add_to(m)
    MeasureControl(primary_length_unit="kilometers").add_to(m)
    MiniMap(toggle_display=True, position="bottomleft").add_to(m)
    folium.LayerControl(collapsed=True).add_to(m)
    if pts:
        dlat = [p[0] for p in pts]
        dlon = [p[1] for p in pts]
        pad = max(p[2] for p in pts) / 111
        m.fit_bounds([[min(dlat) - pad, min(dlon) - pad], [max(dlat) + pad, max(dlon) + pad]])

    out = st_folium(m, height=640, use_container_width=True, returned_objects=["last_clicked"], key="map")
    lg = st.columns(4)
    lg[0].caption("Pin colour: 🟠 Operational  🔵 Under construction  🟣 Planned")
    lg[1].caption("🟢 Place in one catchment  🔴 Shared by 2+ plants")


# ---------- analytics ----------
with tab_an:
    if not nv:
        st.info("Select at least one plant and place type, and keep 'Show places on map' on, to see analytics.")
    else:
        TPL = dict(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", margin=dict(l=10, r=10, t=40, b=10))
        a, b = st.columns(2)
        per = pairs.groupby("plant").osm_id.nunique().reset_index(name="places").sort_values("places")
        fig = px.bar(per, x="places", y="plant", orientation="h", title="Places in range, by plant", color_discrete_sequence=["#f0a62b"])
        a.plotly_chart(fig.update_layout(**TPL), **W)
        fig = px.histogram(villages, x="distance_km", nbins=14, title="Distance to nearest plant (km)", color_discrete_sequence=["#3fc5b6"])
        b.plotly_chart(fig.update_layout(**TPL, bargap=0.05), **W)

        c1, c2 = st.columns(2)
        tp = villages.groupby("type").size().reset_index(name="count")
        fig = px.pie(tp, names="type", values="count", hole=0.55, title="Place types", color_discrete_sequence=["#3fc5b6", "#f0a62b", "#4aa3ff", "#a78bfa"])
        c1.plotly_chart(fig.update_layout(**TPL), **W)
        eff = (pairs.groupby("plant").agg(places=("osm_id", "nunique"), population=("population", "sum")).reset_index()
               .merge(plants[["name", "capacity_tpd"]], left_on="plant", right_on="name").drop(columns="name"))
        eff["places_per_TPD"] = (eff.places / eff.capacity_tpd.where(eff.capacity_tpd > 0)).round(2)
        c2.markdown("**Catchment efficiency**")
        c2.dataframe(eff.sort_values("places", ascending=False), **W, hide_index=True)

        st.markdown("**Competition for feedstock: places inside more than one catchment**")
        sh = villages[villages.covered_by > 1][["village", "type", "covered_by", "all_plants"]]
        st.dataframe(sh, **W, hide_index=True) if len(sh) else st.caption("No overlapping catchments at this radius.")

# ---------- places ----------
with tab_v:
    if not nv:
        st.info("No places to show yet.")
    else:
        q = st.text_input("Search by name")
        show = villages if not q else villages[villages.village.str.contains(q, case=False, na=False)]
        cols = ["village", "type", "nearest_plant", "distance_km", "covered_by", "population", "lat", "lon"]
        st.dataframe(show[cols].round(3), **W, hide_index=True,
                     column_config={"distance_km": st.column_config.NumberColumn("Distance (km)", format="%.1f")})
        st.download_button("Download places (CSV)", show[cols].to_csv(index=False).encode(), "places_in_radius.csv", "text/csv")

# ---------- procurement model ----------
with tab_proc:
    import procurement
    procurement.render(plants, W)

# ---------- registry ----------
with tab_reg:
    st.caption("Plants come from your spreadsheet. Edit the Excel file (or Google Sheet), then reload the page.")
    st.dataframe(plants, hide_index=True, **W)
