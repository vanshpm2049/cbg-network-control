"""Procurement model tab: priority score, fleet sizing, harvest calendar. Uses SAMPLE village data."""
import math
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

import folium
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from streamlit_folium import st_folium

FILE = Path(__file__).parent / "data" / "paddy-village-dataset.xlsx"
TIER = {"Great": "#3f8f63", "Average": "#e0a526", "Poor": "#cf5a40"}
ZONE = {1: "#4aa3ff", 2: "#a78bfa", 3: "#f0a62b"}
SEASONS = {"Nov-Dec": 3, "Apr-May": 2}  # season -> field-drying buffer (days): humid vs sunny
RAMP = ["#cf5a40", "#e0a526", "#3f8f63"]


def ramp(t: float) -> str:
    t = min(max(t, 0), 1) * (len(RAMP) - 1)
    i = min(int(t), len(RAMP) - 2)
    f = t - i
    a, b = RAMP[i], RAMP[i + 1]
    return "#" + "".join(f"{int(int(a[k:k + 2], 16) * (1 - f) + int(b[k:k + 2], 16) * f):02x}" for k in (1, 3, 5))


@st.cache_data(show_spinner="Reading village dataset...")
def load(data):
    xl = pd.ExcelFile(BytesIO(data) if data else FILE)
    v = xl.parse("Villages")
    v = v[v["Village"].astype(str).str.match(r"^V\d+")].copy()
    a = xl.parse("Assumptions")
    fam = xl.parse("Families") if "Families" in xl.sheet_names else None
    return v, dict(zip(a["Assumption"], a["Value"])), fam


def pick(v, col, need):
    o = v.sort_values("pi", ascending=False)
    o = o[~((o.tier == "Poor") & (o.zone == 3))]  # rule: skip isolated Tier 3 in the outer ring
    take = o[o[col].cumsum().shift(fill_value=0) < need]
    return v.index.isin(take.index)


def render(plants: pd.DataFrame, W: dict):
    st.info("**Sample data.** The 100 villages below are synthetic (no real village or family). "
            "Upload survey data with the same columns below to replace them.")
    up = st.file_uploader("Replace the sample village dataset (.xlsx, same sheets and columns)", type="xlsx", key="vdata")
    if not FILE.exists() and up is None:
        st.warning("Put paddy-village-dataset.xlsx in the data folder, or upload it above.")
        return
    v, A, fam = load(up.getvalue() if up else None)
    v = v.rename(columns={"Grid x": "x", "Grid y": "y", "Road km": "road_km", "Paddy acres, Nov-Dec": "ac_Nov-Dec",
                          "Paddy acres, Apr-May": "ac_Apr-May", "Village": "village", "Main water source": "water"})

    with st.expander("Parameters", expanded=True):
        a1, a2, a3 = st.columns(3)
        req_tpd = a1.number_input("Plant feedstock need (t/day)", 1.0, 5000.0, 200.0, 10.0)
        op_days = a1.number_input("Operating days / year", 100, 365, 300)
        months = a1.number_input("Procurement months per season", 1, 4, 2)
        c = a2.slider("Lost / cattle fodder share (c)", 0.20, 0.45, float(A.get("Lost or kept as cattle fodder", 0.3)), 0.01)
        sell = a2.slider("Share of rest farmers sell to you", 0.1, 1.0, float(A.get("Share of the rest farmers sell to you", 0.5)), 0.05)
        spa = a2.number_input("Straw per acre per harvest (t)", 0.5, 5.0, float(A.get("Straw per acre, each harvest", 2)), 0.1)
        wq = a3.slider("Weight on quantity (wQ)", 0.0, 1.0, 0.65, 0.05, help="Distance weight wD = 1 - wQ")
        gmax = a3.number_input("Reference top-village straw, Gmax (t/yr)", 1000, 10000, 6000, 250)
        tg = a3.number_input("Great tier from (t/yr)", 500, 8000, int(A.get("Great tier from", 3000)), 100)
        ta = a3.number_input("Average tier from (t/yr)", 100, 5000, int(A.get("Average tier from", 1300)), 100)
        safety = st.slider("Procure up to this multiple of the requirement (safety margin)", 1.0, 1.5, 1.1, 0.05)
    with st.expander("Fleet and cost assumptions (placeholders, replace with your quotes)"):
        f1, f2, f3 = st.columns(3)
        h_ac = f1.number_input("Harvester: acres / day", 2.0, 40.0, 12.0, 1.0)
        b_t = f1.number_input("Baler: tonnes / day", 5.0, 100.0, 24.0, 1.0)
        tr_pay = f2.number_input("Truck payload (t)", 3.0, 30.0, 12.0, 1.0)
        tr_spd = f2.number_input("Truck speed (km/h)", 10.0, 60.0, 30.0, 1.0)
        tk_pay = f2.number_input("Tractor-trolley payload (t)", 2.0, 15.0, 6.0, 1.0)
        tk_spd = f3.number_input("Tractor speed (km/h)", 5.0, 30.0, 15.0, 1.0)
        hrs = f3.number_input("Operating hours / day", 4.0, 16.0, 10.0, 1.0)
        ld = f3.number_input("Load + unload per trip (h)", 0.5, 4.0, 1.5, 0.25)
        cgate = f1.number_input("Farm-gate + baling cost (Rs/t)", 0, 10000, 1500, 100)
        ckm = f2.number_input("Truck cost (Rs per t-km)", 0.0, 20.0, 4.0, 0.5)

    # ---- model ----
    rf = float(A.get("Road factor", 1.25))
    radius = float(A.get("Radius", 25))
    dmax = max(v.road_km.max(), radius * rf)
    v["gross"] = (v["ac_Nov-Dec"] + v["ac_Apr-May"]) * spa
    v["net"] = v.gross * (1 - c)
    v["tier"] = np.where(v.gross >= tg, "Great", np.where(v.gross >= ta, "Average", "Poor"))
    smax = gmax * (1 - c)
    v["pi"] = 100 * (wq * np.minimum(v.net / smax, 1) + (1 - wq) * np.maximum(1 - v.road_km / dmax, 0))
    v["zone"] = np.where(v.road_km < dmax / 3, 1, np.where(v.road_km < 2 * dmax / 3, 2, 3))
    v["mode"] = np.where(v.road_km <= 15, "Tractor", "Truck")
    ann = req_tpd * op_days
    season_need = ann / 2
    days = months * 30
    daily, weekly = season_need / days, season_need / days * 7
    for s in SEASONS:
        v[f"buy_{s}"] = v[f"ac_{s}"] * spa * (1 - c) * sell
        v[f"sel_{s}"] = pick(v, f"buy_{s}", season_need * safety)
    v["buy_year"] = v["buy_Nov-Dec"] + v["buy_Apr-May"]

    k = st.columns(6)
    k[0].metric("Annual requirement", f"{ann:,.0f} t")
    k[1].metric("Per season", f"{season_need:,.0f} t", help="Nov-Dec and Apr-May each cover half the year.")
    k[2].metric("Daily target", f"{daily:,.0f} t")
    k[3].metric("Weekly target", f"{weekly:,.0f} t")
    k[4].metric("Buyable supply / year", f"{v.buy_year.sum():,.0f} t", f"{v.buy_year.sum() / ann * 100:,.0f}% of need")
    acres_day = daily / (spa * (1 - c) * sell)
    k[5].metric("Min. harvesters", f"{math.ceil(acres_day / h_ac)}", help=f"{acres_day:,.0f} acres/day must be cut and baled to reach {daily:,.0f} t/day.")

    t_grid, t_rank, t_fleet, t_cal = st.tabs(["Village grid", "Priority ranking", "Fleet and cost", "Harvest calendar"])

    # ---- village grid ----
    with t_grid:
        view = st.radio("Colour by", ["Tier", "Priority score", "Zone", "Procure Nov-Dec", "Procure Apr-May"], horizontal=True)
        if view == "Tier":
            col = v.tier.map(TIER)
        elif view == "Priority score":
            col = v.pi.map(lambda p: ramp(p / 100))
        elif view == "Zone":
            col = v.zone.map(ZONE)
        else:
            col = v[f"sel_{view.split()[1]}"].map({True: "#3f8f63", False: "#3a4640"})
        hover = (v.village + "<br>" + v.tier + " tier, zone " + v.zone.astype(str) + "<br>" + v.road_km.round(1).astype(str) + " km by road<br>"
                 + "Priority " + v.pi.round(1).astype(str) + "<br>Buyable " + v.buy_year.round(0).astype(int).astype(str) + " t/yr")
        r_cells = radius / (v.road_km / (np.hypot(v.x, v.y).replace(0, np.nan) * rf)).median()
        fig = go.Figure()
        for x, y, cc in zip(v.x, v.y, col):
            fig.add_shape(type="rect", x0=x - .5, x1=x + .5, y0=y - .5, y1=y + .5, fillcolor=cc, line=dict(color="#0d1512", width=1.5), layer="below")
        fig.add_trace(go.Scatter(x=v.x, y=v.y, mode="markers", marker=dict(size=22, opacity=0), hovertext=hover, hoverinfo="text", showlegend=False))
        fig.add_shape(type="circle", x0=-r_cells, x1=r_cells, y0=-r_cells, y1=r_cells, line=dict(color="#e8eeea", width=3))
        fig.add_trace(go.Scatter(x=[0], y=[0], mode="markers+text", text=["Plant"], textposition="top right",
                                 marker=dict(size=13, color="red", line=dict(color="white", width=2)), showlegend=False))
        fig.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", height=640,
                          margin=dict(l=0, r=0, t=10, b=0), xaxis=dict(visible=False, range=[-r_cells - 1, r_cells + 1]),
                          yaxis=dict(visible=False, scaleanchor="x", range=[-r_cells - 1, r_cells + 1]))
        g1, g2 = st.columns([3, 1])
        g1.plotly_chart(fig, **W)
        with g2:
            st.markdown("**Legend**")
            if view == "Tier":
                st.caption(f"🟩 Great: from {tg:,} t/yr\n\n🟨 Average: from {ta:,} t/yr\n\n🟥 Poor: below {ta:,} t/yr")
            elif view == "Zone":
                st.caption("🟦 Zone 1: inner ring\n\n🟪 Zone 2: mid ring\n\n🟧 Zone 3: outer ring")
            elif view == "Priority score":
                st.caption("Red = low priority, green = high (0 to 100).")
            else:
                st.caption("Green = in the procurement set for this season, grey = not needed. Poor-tier villages in the outer ring are skipped.")
            st.caption("1 square = 1 village. Hover for details.")
            for s in SEASONS:
                m = v[f"sel_{s}"]
                st.metric(f"{s}: villages used", f"{int(m.sum())} of {len(v)}", f"covers {v.loc[m, f'buy_{s}'].sum() / season_need * 100:,.0f}% of need")

        st.markdown("**Same villages on the real map** (sample positions laid around a plant, 1 grid square = 1 village)")
        if len(plants):
            pn = st.selectbox("Centre the sample villages on plant", list(plants.name), key="proc_plant")
            p = plants[plants.name == pn].iloc[0]
            cell_km = radius / r_cells
            dlat, dlon = cell_km / 111.32, cell_km / (111.32 * math.cos(math.radians(p.lat)))
            m = folium.Map(location=[p.lat, p.lon], zoom_start=9, tiles=None, control_scale=True)
            folium.TileLayer("OpenStreetMap", name="Street").add_to(m)
            folium.TileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
                             name="Satellite", attr="Imagery &copy; Esri", show=False).add_to(m)
            for r in v.itertuples():
                la, lo = p.lat + r.y * dlat, p.lon + r.x * dlon
                folium.Rectangle([[la - dlat / 2, lo - dlon / 2], [la + dlat / 2, lo + dlon / 2]], color="#0d1512", weight=1,
                                 fill=True, fill_color=col[r.Index], fill_opacity=.7,
                                 tooltip=f"{r.village} ({r.tier}) {r.road_km:.1f} km, priority {r.pi:.0f}").add_to(m)
            folium.Circle([p.lat, p.lon], radius=radius * 1000, color="#fff", weight=2, fill=False).add_to(m)
            folium.Marker([p.lat, p.lon], tooltip=pn).add_to(m)
            folium.LayerControl(collapsed=True).add_to(m)
            st_folium(m, height=520, use_container_width=True, returned_objects=[], key="proc_map")
        else:
            st.caption("Load your plants in the sidebar to see this on the map.")

    # ---- ranking ----
    with t_rank:
        r1, r2 = st.columns(2)
        top = v.sort_values("pi", ascending=False)
        fig = go.Figure(go.Bar(x=top.head(20).pi[::-1], y=top.head(20).village[::-1], orientation="h",
                               marker_color=top.head(20).tier[::-1].map(TIER)))
        fig.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", height=420,
                          title="Top 20 villages by priority score", margin=dict(l=10, r=10, t=40, b=10))
        r1.plotly_chart(fig, **W)
        cum = go.Figure()
        for s, colr in (("Nov-Dec", "#f0a62b"), ("Apr-May", "#3fc5b6")):
            o = v.sort_values("pi", ascending=False)
            cum.add_trace(go.Scatter(x=list(range(1, len(o) + 1)), y=o[f"buy_{s}"].cumsum(), name=s, line=dict(color=colr, width=3)))
        cum.add_hline(y=season_need, line_dash="dash", line_color="#fff", annotation_text=f"Season need {season_need:,.0f} t")
        cum.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", height=420,
                          title="Villages needed (in priority order) to meet the season requirement",
                          xaxis_title="Villages procured, highest priority first", yaxis_title="Cumulative buyable straw (t)",
                          margin=dict(l=10, r=10, t=40, b=10), legend=dict(orientation="h", y=-0.2))
        r2.plotly_chart(cum, **W)
        cols = ["village", "tier", "zone", "mode", "road_km", "gross", "net", "buy_Nov-Dec", "buy_Apr-May", "pi", "sel_Nov-Dec", "sel_Apr-May"]
        st.dataframe(top[cols].round(1), hide_index=True, height=360, **W)
        st.download_button("Download ranking (CSV)", top[cols].round(2).to_csv(index=False).encode(), "village_priority.csv", "text/csv")
        st.caption("Priority = 100 x [wQ x min(net surplus / Smax, 1) + wD x max(1 - road distance / Dmax, 0)]. Net surplus = gross straw x (1 - c).")

    # ---- fleet and cost ----
    with t_fleet:
        rows, zrows = [], []
        for s in SEASONS:
            sel = v[v[f"sel_{s}"]]
            w = sel[f"buy_{s}"]
            share_truck = w[sel["mode"] == "Truck"].sum() / max(w.sum(), 1e-9)
            km_t = np.average(sel.road_km[sel["mode"] == "Truck"], weights=w[sel["mode"] == "Truck"]) if share_truck > 0 else 0
            km_k = np.average(sel.road_km[sel["mode"] == "Tractor"], weights=w[sel["mode"] == "Tractor"]) if share_truck < 1 else 0
            rt_t, rt_k = 2 * km_t / tr_spd + ld, 2 * km_k / tk_spd + ld
            rows.append({"Season": s, "Daily target (t)": round(daily), "Villages used": len(sel),
                         "Harvesters": math.ceil(acres_day / h_ac), "Balers": math.ceil(daily / b_t),
                         "Tractor-trolleys": math.ceil(daily * (1 - share_truck) * rt_k / (tk_pay * hrs)),
                         "Trucks": math.ceil(daily * share_truck * rt_t / (tr_pay * hrs)),
                         "Share by truck": f"{share_truck * 100:.0f}%", "Avg delivered cost (Rs/t)": round(np.average(cgate + 2 * sel.road_km * ckm, weights=w))})
            for z in (1, 2, 3):
                q = sel[sel.zone == z]
                zrows.append({"Season": s, "Zone": z, "Villages": len(q), "Procured (t)": round(q[f"buy_{s}"].sum()),
                              "Avg km": round(q.road_km.mean(), 1) if len(q) else 0,
                              "Cost (Rs/t)": round(np.average(cgate + 2 * q.road_km * ckm, weights=q[f"buy_{s}"])) if len(q) else 0})
        fl = pd.DataFrame(rows)
        st.markdown("**Equipment needed to hit the daily target**")
        st.dataframe(fl, hide_index=True, **W)
        mx = fl[["Harvesters", "Balers", "Tractor-trolleys", "Trucks"]].max()
        st.success("Mobilise for the peak season: " + ", ".join(f"{n} {k_.lower()}" for k_, n in mx.items()) + ".")
        st.markdown("**By ring** (Zone 1 inner, Zone 3 outer)")
        st.dataframe(pd.DataFrame(zrows), hide_index=True, **W)
        st.caption("Trucks = daily t x round-trip hours / (payload x operating hours). Harvesters = acres/day needed / acres per harvester. "
                   "Cost = farm-gate + 2 x km x Rs per t-km. All equipment and cost inputs are placeholders.")

    # ---- calendar ----
    with t_cal:
        if fam is None:
            st.info("The dataset has no Families sheet, so weekly harvest curves are unavailable.")
        else:
            cc = st.columns(2)
            for i, s in enumerate(SEASONS):
                f = fam[fam[f"Paddy acres, {s}"] > 0]
                f = f[f.Village.isin(v.loc[v[f"sel_{s}"], "village"])]
                t = f[f"{s} harvest"] + pd.to_timedelta(SEASONS[s], unit="D")
                wk = t.dt.to_period("W-SUN").dt.start_time
                tons = (f[f"Paddy acres, {s}"] * spa * (1 - c) * sell).groupby(wk).sum()
                fig = go.Figure(go.Bar(x=tons.index, y=tons.values, marker_color="#f0a62b" if i == 0 else "#3fc5b6"))
                fig.add_hline(y=weekly, line_dash="dash", line_color="#fff", annotation_text=f"Weekly target {weekly:,.0f} t")
                fig.update_layout(template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", height=360,
                                  title=f"{s}: straw ready for pickup per week (selected villages)", margin=dict(l=10, r=10, t=40, b=10), yaxis_title="Tonnes")
                cc[i].plotly_chart(fig, **W)
                cc[i].caption(f"{int((tons >= weekly).sum())} of {len(tons)} weeks meet the target. Pickup = harvest date + {SEASONS[s]} days field drying.")
        with st.expander("Harvest-window estimator for one plot"):
            e1, e2, e3 = st.columns(3)
            td = e1.date_input("Transplanting date", date(2027, 7, 10))
            dur = e1.selectbox("Variety", ["Short (~120 days)", "Medium (~140 days)", "Long (~155 days)"], index=1)
            nur = e2.number_input("Nursery age (days)", 0, 40, 28)
            wadj = e2.slider("Weather adjustment (days)", -5, 7, 0)
            dr = e3.slider("Drainage / rain delay (days)", 0, 7, 0)
            bd = e3.slider("Field-drying buffer (days)", 1, 4, 3)
            lv = {"S": 120, "M": 140, "L": 155}[dur[0]] - nur
            dh = td + timedelta(days=lv + wadj + dr)
            dp = dh + timedelta(days=bd)
            m = st.columns(4)
            m[0].metric("Harvest date", f"{dh:%d %b %Y}")
            m[1].metric("Bale / dispatch date", f"{dp:%d %b %Y}")
            m[2].metric("Reserve fleet (T-30)", f"{dp - timedelta(days=30):%d %b}")
            m[3].metric("Dispatch lock (T-3)", f"{dp - timedelta(days=3):%d %b}")
            st.caption("T-10 (" + f"{dp - timedelta(days=10):%d %b}" + "): re-run with the 10-day rain forecast and shift tractors to drier clusters.")
