"""First interactive map UI for Bus Journey Optimizer.

Launch from the project root with:
    python -m streamlit run frontend/app.py
"""

from __future__ import annotations

from pathlib import Path

import folium
import streamlit as st
from folium.plugins import FastMarkerCluster
from streamlit.components.v1 import html

from backend.repository import DEFAULT_DB_PATH, BusRepository


TAIPEI_CENTER = (25.0478, 121.5319)
MAP_HEIGHT = 720


@st.cache_data(ttl=300, show_spinner="讀取本機站牌資料…")
def load_mapped_stops(database_path: str) -> tuple[list[dict], str]:
    repository = BusRepository(database_path)
    stops = repository.map_stops()
    summary = repository.summary()
    return stops, str(summary["last_synced_at"])


@st.cache_data(ttl=300)
def search_stop_names(database_path: str, query: str) -> list[str]:
    """Return unique station names matching a partial user query."""
    if len(query.strip()) < 2:
        return []
    matches = BusRepository(database_path).search_stops(query, limit=100)
    return list(dict.fromkeys(
        str(stop["name_zh"]).strip()
        for stop in matches
        if stop.get("name_zh") and str(stop["name_zh"]).strip()
    ))


def station_search_column(database_path: str, *, title: str, query_key: str,
                          choice_key: str) -> str | None:
    st.markdown(f"**{title}**")
    query = st.text_input(
        title,
        placeholder="輸入站牌名稱，例如：捷運永春站",
        key=query_key,
        label_visibility="collapsed",
    )
    names = search_stop_names(database_path, query)
    if len(query.strip()) < 2:
        st.caption("請輸入至少 2 個字，再從符合的站名中選擇。")
        return None
    if not names:
        st.caption("沒有找到符合的站名；請確認名稱或先同步站牌資料。")
        return None
    return st.selectbox(
        f"{title}搜尋結果",
        options=names,
        index=None,
        placeholder="選擇站牌",
        key=f"{choice_key}:{query.strip()}",
        label_visibility="collapsed",
    )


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
        st.warning("找不到本機 SQLite 資料庫。請先在專案資料夾執行 `python -m backend sync`。")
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
    linked_stop_records = sum(int(stop.get("source_record_count") or 1) for stop in stops)
    metric_col.metric("\u5be6\u969b\u7ad9\u724c\u4f4d\u7f6e", f"{len(stops):,}")
    sync_col.caption(f"靜態資料最後同步（UTC）：{last_sync}")
    st.caption(f"\u5df2\u5c07 {linked_stop_records:,} \u7b46\u8def\u7dda\u7ad9\u724c\u8cc7\u6599\u4f9d\u7ad9\u4f4d\u8207\u5ea7\u6a19\u5408\u4f75\uff1b\u5730\u5716\u7fa4\u96c6\u6578\u4ee3\u8868\u9644\u8fd1\u4e0d\u540c\u7ad9\u4f4d\u6578\u3002")

    st.subheader("搜尋公車站牌")
    st.caption("輸入起點與終點站名，從符合的站牌中選擇。")
    origin_col, destination_col = st.columns(2)
    with origin_col:
        origin_stop = station_search_column(
            str(database_path), title="起點站牌", query_key="origin_query",
            choice_key="origin_choice",
        )
    with destination_col:
        destination_stop = station_search_column(
            str(database_path), title="終點站牌", query_key="destination_query",
            choice_key="destination_choice",
        )
    if origin_stop and destination_stop:
        st.info(f"已選擇：{origin_stop} → {destination_stop}。")

    map_view = build_stop_map(stops)
    html(map_view.get_root().render(), height=MAP_HEIGHT, scrolling=False)
    st.caption("底圖由 OpenStreetMap 提供，需要網路連線；站牌座標取自本機 SQLite。")


if __name__ == "__main__":
    main()
