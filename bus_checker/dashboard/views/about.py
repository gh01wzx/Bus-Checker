from __future__ import annotations

import streamlit as st

from bus_checker import __version__
from bus_checker.dashboard import ui


def render() -> None:
    ui.header("Methodology", "Definitions, data sources and known limitations.")
    st.markdown(
        """
### Reliability

- **Observed stop event.** One stop per trip, using the latest eligible report. Reports more than 60 seconds
  ahead of the feed are excluded as predictions.
- **On time.** −60 to +300 seconds inclusive. Values below this range are early and values above it are late.
- **Delay percentiles.** Estimated from one-minute buckets. Estimates in a tail bucket are shown as bounds.
- **Trips.** Tracked trips have an observed stop. Cancelled trips have a latest report of `CANCELED` and no
  observed stops. Scheduled trips use the saved GTFS timetable for that date.

### Reading the numbers

- Collection coverage counts five-minute API slots. Service delivery compares observed trips with the saved
  timetable. During a collection gap, some trips are unobserved.
- Vehicle delays, speeds and occupancy come from vehicle reports. Occupancy describes samples of positions.
- Dates use Pacific/Auckland time. Trips past midnight belong to the service day they started. Routes and stops
  use their public codes.
        """
    )
    st.caption(
        f"Bus Checker {__version__}. Data: Auckland Transport, licensed under CC BY 4.0 "
        "(https://dev-portal.at.govt.nz/). Map data © OpenStreetMap contributors."
    )
