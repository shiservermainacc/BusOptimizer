"""First interactive map UI for Bus Journey Optimizer.

Launch from the project root with:
    python -m streamlit run frontend/app.py
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import folium
import streamlit as st
from folium.plugins import MarkerCluster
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


@st.cache_data(ttl=300, show_spinner="載入站名選項…")
def load_station_names(database_path: str) -> list[str]:
    return BusRepository(database_path).stop_names()


def station_search(station_names: list[str], *, label: str, key: str) -> str | None:
    """Inline searchable selector backed by all distinct local stop names."""
    return st.selectbox(
        label,
        options=station_names,
        index=None,
        placeholder="輸入站名搜尋，例如：臺灣科技大學",
        key=key,
        filter_mode="contains",
    )


def run_live_command(origin: str, destination: str) -> tuple[int, str]:
    """Run the existing backend live planner without duplicating its logic."""
    project_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"
    command = [
        sys.executable, "-m", "backend", "live", origin, destination,
        "--alternatives", "50",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=project_root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "即時規劃逾時。請稍後再試；若 TDX 回覆 HTTP 429，請等待頻率限制解除。"
    except OSError as exc:
        return 1, f"無法啟動後端規劃器：{exc}"

    output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    return result.returncode, output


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
    station_cluster = MarkerCluster(
        name="公車站牌",
        maxClusterRadius=38,
        show=True,
    ).add_to(map_view)
    locations = []
    for stop in stops:
        if stop.get("latitude") is None or stop.get("longitude") is None:
            continue
        location = [float(stop["latitude"]), float(stop["longitude"])]
        locations.append(location)
        stop_name = str(stop.get("name_zh") or "公車站牌")
        marker = folium.Marker(location=location, tooltip=stop_name)
        folium.Popup(stop_name, max_width=260).add_to(marker)
        marker.add_to(station_cluster)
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
        load_station_names.clear()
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
    st.caption("在起點或終點欄位直接輸入站名，符合的站點會立即篩選出來。")
    station_names = load_station_names(str(database_path))
    with st.form("journey_search", clear_on_submit=False):
        origin_col, destination_col, navigation_col = st.columns([1, 1, 0.7])
        with origin_col:
            origin_stop = station_search(station_names, label="起點站牌", key="origin_stop")
        with destination_col:
            destination_stop = station_search(
                station_names, label="終點站牌", key="destination_stop",
            )
        with navigation_col:
            st.markdown("**導航**")
            navigation_clicked = st.form_submit_button(
                "開始導航",
                type="primary",
                use_container_width=True,
            )
    if navigation_clicked:
        st.session_state.pop("live_output", None)
        st.session_state.pop("live_exit_code", None)
        st.session_state.pop("live_query", None)
        if not origin_stop or not destination_stop:
            st.warning("請先選擇起點與終點站牌。")
        else:
            st.session_state["live_query"] = (origin_stop, destination_stop)
            with st.spinner("正在查詢 TDX 即時 ETA 並計算候選路線…"):
                exit_code, output = run_live_command(origin_stop, destination_stop)
            st.session_state["live_exit_code"] = exit_code
            st.session_state["live_output"] = output

    map_view = build_stop_map(stops)
    html(map_view.get_root().render(), height=MAP_HEIGHT, scrolling=False)
    if st.session_state.get("live_output") is not None:
        st.subheader("即時行程結果")
        query = st.session_state.get("live_query")
        if query:
            st.caption(f"{query[0]} → {query[1]}")
        if st.session_state.get("live_exit_code", 1) != 0:
            st.error("這次規劃未能完整完成；下方會顯示後端回報的原因。")
        st.code(st.session_state["live_output"], language=None)
    st.caption("底圖由 OpenStreetMap 提供，需要網路連線；站牌座標取自本機 SQLite。")


if __name__ == "__main__":
    main()
