"""First interactive map UI for Bus Journey Optimizer.

Launch from the project root with:
    python -m streamlit run bus_optimizer/app.py
"""

from __future__ import annotations

from pathlib import Path

import folium
import streamlit as st
from folium.plugins import FastMarkerCluster
from streamlit.components.v1 import html

from bus_optimizer.repository import DEFAULT_DB_PATH, BusRepository


TAIPEI_CENTER = (25.0478, 121.5319)
MAP_HEIGHT = 720


@st.cache_data(ttl=300, show_spinner="讀取本機站牌資料…")
def load_mapped_stops(database_path: str) -> tuple[list[dict], str]:
    repository = BusRepository(database_path)
    stops = repository.map_stops()
    summary = repository.summary()
    return stops, str(summary["last_synced_at"])


def build_stop_map(stops: list[dict]) -> folium.Map:
    """Build a whole-Taipei OSM map with clustered stop markers."""
    map_view = folium.Map(
        location=TAIPEI_CENTER,
        zoom_start=10,
        min_zoom=8,
        max_zoom=19,
        tiles="OpenStreetMap",
        control_scale=True,
        prefer_canvas=True,
    )
    locations = [
        [float(stop["latitude"]), float(stop["longitude"])]
        for stop in stops
        if stop.get("latitude") is not None and stop.get("longitude") is not None
    ]
    FastMarkerCluster(
        data=locations,
        name="公車站牌",
        maxClusterRadius=38,
        show=True,
    ).add_to(map_view)
    if locations:
        south = min(point[0] for point in locations)
        north = max(point[0] for point in locations)
        west = min(point[1] for point in locations)
        east = max(point[1] for point in locations)
        map_view.fit_bounds([[south, west], [north, east]], padding=(18, 18), max_zoom=11)
    folium.LayerControl(collapsed=True).add_to(map_view)
    return map_view


def main() -> None:
    st.set_page_config(page_title="Bus Journey Optimizer", layout="wide")
    st.title("Bus Journey Optimizer")
    st.caption("臺北市公車站牌地圖｜可拖曳、縮放；站牌以群集標記呈現。")

    database_path = Path(DEFAULT_DB_PATH)
    if not database_path.exists():
        st.warning("找不到本機 SQLite 資料庫。請先在專案資料夾執行 `python -m bus_optimizer sync`。")
        return

    if st.button("重新載入站牌"):
        load_mapped_stops.clear()
        st.rerun()

    with st.spinner("載入台北公車站牌…"):
        stops, last_sync = load_mapped_stops(str(database_path))
    if not stops:
        st.warning("SQLite 中沒有帶座標的站牌；請先同步靜態公車資料。")
        return

    metric_col, sync_col = st.columns([1, 3])
    metric_col.metric("地圖站牌數", f"{len(stops):,}")
    sync_col.caption(f"靜態資料最後同步（UTC）：{last_sync}")

    map_view = build_stop_map(stops)
    html(map_view.get_root().render(), height=MAP_HEIGHT, scrolling=False)
    st.caption("底圖由 OpenStreetMap 提供，需要網路連線；站牌座標取自本機 SQLite。")


if __name__ == "__main__":
    main()
