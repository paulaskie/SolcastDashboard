import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from database import connect_database

import openmeteo_requests

import pandas as pd
import requests_cache
from retry_requests import retry

APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("SOLCAST_DB_PATH", str(APP_DIR / "solcast_history.sqlite3")))
LOCATION_LATITUDE = -32.9295
LOCATION_LONGITUDE = 151.7801
OPENMETEO_REQUEST_TIMEOUT_SECONDS = 60

archive_parser = argparse.ArgumentParser(description="Fetch Open-Meteo satellite archive and forecast data.")
default_archive_end_date = pd.Timestamp.now(tz="Australia/Sydney").date() - pd.Timedelta(days=1)
archive_parser.add_argument(
	"--start-date", default=(default_archive_end_date - pd.Timedelta(days=12)).isoformat(),
)
archive_parser.add_argument("--end-date", default=default_archive_end_date.isoformat())
archive_args = archive_parser.parse_args()
archive_start_date = pd.Timestamp(archive_args.start_date).date()
archive_end_date = pd.Timestamp(archive_args.end_date).date()
if archive_end_date < archive_start_date:
	raise ValueError("Open-Meteo archive end date must be on or after the start date.")

# Setup the Open-Meteo API client with cache and retry on error
cache_session = requests_cache.CachedSession('.cache', expire_after = 0)
retry_session = retry(cache_session, retries = 5, backoff_factor = 0.2)
openmeteo = openmeteo_requests.Client(session = retry_session)

# Make sure all required weather variables are listed here
# The order of variables in hourly or daily is important to assign them correctly below
url = "https://satellite-api.open-meteo.com/v1/archive"
params = {
	"latitude": LOCATION_LATITUDE,
	"longitude": LOCATION_LONGITUDE,
	"daily": ["sunrise", "sunset", "daylight_duration", "sunshine_duration", "shortwave_radiation_sum"],
	"hourly": ["shortwave_radiation", "direct_radiation", "diffuse_radiation", "direct_normal_irradiance", "shortwave_radiation_clear_sky", "global_tilted_irradiance", "terrestrial_radiation"],
	"models": "jma_jaxa_himawari",
	"timezone": "auto",
	"tilt": 22,
	"azimuth": 180,
	"temporal_resolution": "native",
	"start_date": archive_start_date.isoformat(),
	# The satellite archive is published with a delay and currently ends at yesterday.
	"end_date": archive_end_date.isoformat(),
}
responses = openmeteo.weather_api(
	url, params=params, timeout=OPENMETEO_REQUEST_TIMEOUT_SECONDS,
)

# Fetch east-facing GTI separately; Open-Meteo accepts one azimuth per request.
east_params = {**params, "hourly": ["global_tilted_irradiance"], "azimuth": -90}
east_response = openmeteo.weather_api(
	url, params=east_params, timeout=OPENMETEO_REQUEST_TIMEOUT_SECONDS,
)[0]
east_hourly = east_response.Hourly()
east_hourly_dataframe = pd.DataFrame({
	"date": pd.date_range(
		start=pd.to_datetime(east_hourly.Time(), unit="s", utc=True),
		end=pd.to_datetime(east_hourly.TimeEnd(), unit="s", utc=True),
		freq=pd.Timedelta(seconds=east_hourly.Interval()), inclusive="left",
	).tz_convert(east_response.Timezone().decode()),
	"global_tilted_irradiance_east": east_hourly.Variables(0).ValuesAsNumpy(),
})

# Process first location. Add a for-loop for multiple locations or weather models
response = responses[0]
latitude = response.Latitude()
longitude = response.Longitude()
elevation = response.Elevation()
local_timezone = response.Timezone().decode()
timezone_abbreviation = response.TimezoneAbbreviation().decode()
utc_offset_seconds = response.UtcOffsetSeconds()

# Process hourly data. The order of variables needs to be the same as requested.
hourly = response.Hourly()
hourly_shortwave_radiation = hourly.Variables(0).ValuesAsNumpy()
hourly_direct_radiation = hourly.Variables(1).ValuesAsNumpy()
hourly_diffuse_radiation = hourly.Variables(2).ValuesAsNumpy()
hourly_direct_normal_irradiance = hourly.Variables(3).ValuesAsNumpy()
hourly_shortwave_radiation_clear_sky = hourly.Variables(4).ValuesAsNumpy()
hourly_global_tilted_irradiance = hourly.Variables(5).ValuesAsNumpy()
hourly_terrestrial_radiation = hourly.Variables(6).ValuesAsNumpy()

hourly_data = {
	"date": pd.date_range(
		start = pd.to_datetime(hourly.Time(), unit = "s", utc = True),
		end =  pd.to_datetime(hourly.TimeEnd(), unit = "s", utc = True),
		freq = pd.Timedelta(seconds = hourly.Interval()),
		inclusive = "left"
	).tz_convert(response.Timezone().decode())
}

hourly_data["shortwave_radiation"] = hourly_shortwave_radiation
hourly_data["direct_radiation"] = hourly_direct_radiation
hourly_data["diffuse_radiation"] = hourly_diffuse_radiation
hourly_data["direct_normal_irradiance"] = hourly_direct_normal_irradiance
hourly_data["shortwave_radiation_clear_sky"] = hourly_shortwave_radiation_clear_sky
hourly_data["global_tilted_irradiance"] = hourly_global_tilted_irradiance
hourly_data["terrestrial_radiation"] = hourly_terrestrial_radiation

hourly_dataframe = pd.DataFrame(data = hourly_data)
hourly_dataframe = hourly_dataframe.merge(
	east_hourly_dataframe, on="date", how="left", validate="one_to_one",
)

# Process daily data. The order of variables needs to be the same as requested.
daily = response.Daily()
daily_sunrise = daily.Variables(0).ValuesInt64AsNumpy()
daily_sunset = daily.Variables(1).ValuesInt64AsNumpy()
daily_sunrise_local = pd.to_datetime(daily_sunrise, unit = "s", utc = True).tz_convert(response.Timezone().decode())
daily_sunset_local = pd.to_datetime(daily_sunset, unit = "s", utc = True).tz_convert(response.Timezone().decode())
daily_daylight_duration = daily.Variables(2).ValuesAsNumpy()
daily_sunshine_duration = daily.Variables(3).ValuesAsNumpy()
daily_shortwave_radiation_sum = daily.Variables(4).ValuesAsNumpy()

daily_data = {
	# Sunrise identifies the local calendar date represented by each daily value.
	"date": daily_sunrise_local.normalize()
}

daily_data["sunrise"] = daily_sunrise_local
daily_data["sunset"] = daily_sunset_local
daily_data["daylight_duration"] = daily_daylight_duration
daily_data["sunshine_duration"] = daily_sunshine_duration
daily_data["shortwave_radiation_sum"] = daily_shortwave_radiation_sum

daily_dataframe = pd.DataFrame(data = daily_data)


def ensure_weather_tables(conn):
	existing_tables = {
		row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
	}
	for old_table, new_table in (
		("openmeteo_hourly", "openmeteo_estimate_hourly"),
		("openmeteo_daily", "openmeteo_estimate_daily"),
	):
		if old_table in existing_tables and new_table not in existing_tables:
			conn.execute(f'ALTER TABLE "{old_table}" RENAME TO "{new_table}"')
		elif old_table in existing_tables and new_table in existing_tables:
			old_columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{old_table}")')}
			new_columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{new_table}")')}
			shared_columns = sorted(old_columns.intersection(new_columns))
			if shared_columns:
				columns_sql = ", ".join(f'"{column}"' for column in shared_columns)
				conn.execute(
					f'INSERT OR IGNORE INTO "{new_table}" ({columns_sql}) '
					f'SELECT {columns_sql} FROM "{old_table}"'
				)
			conn.execute(f'DROP TABLE "{old_table}"')
	conn.execute("""
		CREATE TABLE IF NOT EXISTS openmeteo_estimate_hourly (
			location_key TEXT NOT NULL,
			time_utc TEXT NOT NULL,
			time_local TEXT NOT NULL,
			shortwave_radiation REAL,
			direct_radiation REAL,
			diffuse_radiation REAL,
			direct_normal_irradiance REAL,
			shortwave_radiation_clear_sky REAL,
			global_tilted_irradiance REAL,
			global_tilted_irradiance_east REAL,
			terrestrial_radiation REAL,
			latitude REAL NOT NULL,
			longitude REAL NOT NULL,
			elevation_m REAL,
			timezone TEXT NOT NULL,
			model TEXT NOT NULL,
			fetched_at_utc TEXT NOT NULL,
			raw_json TEXT NOT NULL,
			PRIMARY KEY (location_key, time_utc)
		)
	""")
	hourly_columns = {row[1] for row in conn.execute("PRAGMA table_info(openmeteo_estimate_hourly)")}
	if "global_tilted_irradiance_east" not in hourly_columns:
		conn.execute("ALTER TABLE openmeteo_estimate_hourly ADD COLUMN global_tilted_irradiance_east REAL")
	conn.execute("""
		CREATE TABLE IF NOT EXISTS openmeteo_estimate_daily (
			location_key TEXT NOT NULL,
			date_local TEXT NOT NULL,
			sunrise_local TEXT,
			sunset_local TEXT,
			daylight_duration REAL,
			sunshine_duration REAL,
			shortwave_radiation_sum REAL,
			latitude REAL NOT NULL,
			longitude REAL NOT NULL,
			elevation_m REAL,
			timezone TEXT NOT NULL,
			model TEXT NOT NULL,
			fetched_at_utc TEXT NOT NULL,
			raw_json TEXT NOT NULL,
			PRIMARY KEY (location_key, date_local)
		)
	""")


def json_value(value):
	if pd.isna(value):
		return None
	if isinstance(value, (pd.Timestamp, datetime)):
		return value.isoformat()
	if hasattr(value, "item"):
		return value.item()
	return value


def save_openmeteo_data(hourly_df, daily_df):
	location_key = f"{latitude:.4f},{longitude:.4f}:{params['models']}"
	fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
	metadata = {
		"latitude": latitude,
		"longitude": longitude,
		"elevation_m": elevation,
		"timezone": local_timezone,
		"timezone_abbreviation": timezone_abbreviation,
		"utc_offset_seconds": utc_offset_seconds,
		"model": params["models"],
	}
	conn = connect_database(DB_PATH)
	ensure_weather_tables(conn)
	with conn:
		# Correct legacy daily keys if a timezone/DST conversion labeled them by the prior day.
		conn.execute("""
			DELETE FROM openmeteo_estimate_daily
			WHERE location_key = ? AND date_local <> substr(sunrise_local, 1, 10)
		""", (location_key,))
		for _, row in hourly_df.iterrows():
			local_time = pd.Timestamp(row["date"])
			time_utc = local_time.tz_convert("UTC").isoformat()
			values = {key: json_value(row[key]) for key in hourly_df.columns if key != "date"}
			raw = json.dumps({**metadata, "time_local": local_time.isoformat(), **values}, separators=(",", ":"))
			conn.execute("""
				INSERT INTO openmeteo_estimate_hourly
			(location_key, time_utc, time_local, shortwave_radiation, direct_radiation,
			 diffuse_radiation, direct_normal_irradiance, shortwave_radiation_clear_sky,
			 global_tilted_irradiance, global_tilted_irradiance_east, terrestrial_radiation, latitude, longitude,
				 elevation_m, timezone, model, fetched_at_utc, raw_json)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(location_key, time_utc) DO UPDATE SET
				 time_local=excluded.time_local,
				 shortwave_radiation=excluded.shortwave_radiation,
				 direct_radiation=excluded.direct_radiation,
				 diffuse_radiation=excluded.diffuse_radiation,
				 direct_normal_irradiance=excluded.direct_normal_irradiance,
				 shortwave_radiation_clear_sky=excluded.shortwave_radiation_clear_sky,
				 global_tilted_irradiance=excluded.global_tilted_irradiance,
				 global_tilted_irradiance_east=excluded.global_tilted_irradiance_east,
				 terrestrial_radiation=excluded.terrestrial_radiation,
				 elevation_m=excluded.elevation_m, timezone=excluded.timezone,
				 fetched_at_utc=excluded.fetched_at_utc, raw_json=excluded.raw_json
			""", (
				location_key, time_utc, local_time.isoformat(),
				*[values.get(key) for key in (
					"shortwave_radiation", "direct_radiation", "diffuse_radiation",
					"direct_normal_irradiance", "shortwave_radiation_clear_sky",
				"global_tilted_irradiance", "global_tilted_irradiance_east", "terrestrial_radiation",
				)],
				latitude, longitude, elevation, local_timezone, params["models"], fetched_at, raw,
			))
		for _, row in daily_df.iterrows():
			local_date = pd.Timestamp(row["date"]).date().isoformat()
			values = {key: json_value(row[key]) for key in daily_df.columns if key != "date"}
			raw = json.dumps({**metadata, "date_local": local_date, **values}, separators=(",", ":"))
			conn.execute("""
				INSERT INTO openmeteo_estimate_daily
				(location_key, date_local, sunrise_local, sunset_local, daylight_duration,
				 sunshine_duration, shortwave_radiation_sum, latitude, longitude, elevation_m,
				 timezone, model, fetched_at_utc, raw_json)
				VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(location_key, date_local) DO UPDATE SET
				 sunrise_local=excluded.sunrise_local, sunset_local=excluded.sunset_local,
				 daylight_duration=excluded.daylight_duration,
				 sunshine_duration=excluded.sunshine_duration,
				 shortwave_radiation_sum=excluded.shortwave_radiation_sum,
				 elevation_m=excluded.elevation_m, timezone=excluded.timezone,
				 fetched_at_utc=excluded.fetched_at_utc, raw_json=excluded.raw_json
			""", (
				location_key, local_date,
				values.get("sunrise"), values.get("sunset"),
				values.get("daylight_duration"), values.get("sunshine_duration"),
				values.get("shortwave_radiation_sum"), latitude, longitude, elevation,
				local_timezone, params["models"], fetched_at, raw,
			))
	conn.close()
	return fetched_at


fetched_at = save_openmeteo_data(hourly_dataframe, daily_dataframe)
print(f"Saved {len(hourly_dataframe)} hourly and {len(daily_dataframe)} daily Open-Meteo rows to {DB_PATH.name} (fetched {fetched_at} UTC).")


# Keep weather-model forecasts separate from the satellite archive observations.
forecast_url = "https://api.open-meteo.com/v1/forecast"
forecast_start_date = pd.Timestamp.now(tz="Australia/Sydney").date()
forecast_params = {
	"latitude": LOCATION_LATITUDE,
	"longitude": LOCATION_LONGITUDE,
	"daily": ["sunrise", "sunset", "daylight_duration", "sunshine_duration", "shortwave_radiation_sum"],
	"minutely_15": ["shortwave_radiation", "direct_radiation", "diffuse_radiation", "direct_normal_irradiance", "shortwave_radiation_clear_sky", "global_tilted_irradiance", "terrestrial_radiation"],
	"timezone": "Australia/Sydney",
	"tilt": 22,
	"azimuth": 180,
	"start_date": forecast_start_date.isoformat(),
	"end_date": (forecast_start_date + pd.Timedelta(days=7)).isoformat(),
}
forecast_response = openmeteo.weather_api(
	forecast_url, params=forecast_params,
	timeout=OPENMETEO_REQUEST_TIMEOUT_SECONDS,
)[0]
east_forecast_params = {
	**forecast_params, "minutely_15": ["global_tilted_irradiance"],
	"daily": [], "azimuth": -90,
}
east_forecast_response = openmeteo.weather_api(
	forecast_url, params=east_forecast_params,
	timeout=OPENMETEO_REQUEST_TIMEOUT_SECONDS,
)[0]

forecast_minutely_15 = forecast_response.Minutely15()
forecast_minutely_15_times = pd.date_range(
	start=pd.to_datetime(forecast_minutely_15.Time(), unit="s", utc=True),
	end=pd.to_datetime(forecast_minutely_15.TimeEnd(), unit="s", utc=True),
	freq=pd.Timedelta(seconds=forecast_minutely_15.Interval()), inclusive="left",
).tz_convert(forecast_response.Timezone().decode())
forecast_minutely_15_df = pd.DataFrame({
	"date": forecast_minutely_15_times,
	"shortwave_radiation": forecast_minutely_15.Variables(0).ValuesAsNumpy(),
	"direct_radiation": forecast_minutely_15.Variables(1).ValuesAsNumpy(),
	"diffuse_radiation": forecast_minutely_15.Variables(2).ValuesAsNumpy(),
	"direct_normal_irradiance": forecast_minutely_15.Variables(3).ValuesAsNumpy(),
	"shortwave_radiation_clear_sky": forecast_minutely_15.Variables(4).ValuesAsNumpy(),
	"global_tilted_irradiance": forecast_minutely_15.Variables(5).ValuesAsNumpy(),
	"terrestrial_radiation": forecast_minutely_15.Variables(6).ValuesAsNumpy(),
})
east_forecast_minutely_15 = east_forecast_response.Minutely15()
east_forecast_times = pd.date_range(
	start=pd.to_datetime(east_forecast_minutely_15.Time(), unit="s", utc=True),
	end=pd.to_datetime(east_forecast_minutely_15.TimeEnd(), unit="s", utc=True),
	freq=pd.Timedelta(seconds=east_forecast_minutely_15.Interval()), inclusive="left",
).tz_convert(east_forecast_response.Timezone().decode())
east_forecast_minutely_15_df = pd.DataFrame({
	"date": east_forecast_times,
	"global_tilted_irradiance_east": east_forecast_minutely_15.Variables(0).ValuesAsNumpy(),
})
forecast_minutely_15_df = forecast_minutely_15_df.merge(
	east_forecast_minutely_15_df, on="date", how="left", validate="one_to_one",
)
forecast_daily = forecast_response.Daily()
forecast_sunrise = pd.to_datetime(
	forecast_daily.Variables(0).ValuesInt64AsNumpy(), unit="s", utc=True,
).tz_convert(forecast_response.Timezone().decode())
forecast_sunset = pd.to_datetime(
	forecast_daily.Variables(1).ValuesInt64AsNumpy(), unit="s", utc=True,
).tz_convert(forecast_response.Timezone().decode())
forecast_daily_df = pd.DataFrame({
	"date": forecast_sunrise.normalize(),
	"sunrise": forecast_sunrise,
	"sunset": forecast_sunset,
	"daylight_duration": forecast_daily.Variables(2).ValuesAsNumpy(),
	"sunshine_duration": forecast_daily.Variables(3).ValuesAsNumpy(),
	"shortwave_radiation_sum": forecast_daily.Variables(4).ValuesAsNumpy(),
})


def save_openmeteo_forecast(hourly_df, daily_df, response):
	latitude = response.Latitude()
	longitude = response.Longitude()
	elevation = response.Elevation()
	timezone_name = response.Timezone().decode()
	model_name = "best_match"
	location_key = f"{latitude:.4f},{longitude:.4f}:forecast:{model_name}"
	fetched_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
	metadata = {
		"latitude": latitude, "longitude": longitude, "elevation_m": elevation,
		"timezone": timezone_name, "model": model_name,
		"north_tilt": 22, "north_azimuth": 180,
		"east_tilt": 22, "east_azimuth": -90,
	}
	conn = connect_database(DB_PATH)
	with conn:
		conn.execute("""
			CREATE TABLE IF NOT EXISTS openmeteo_forecast_hourly (
				location_key TEXT NOT NULL, time_utc TEXT NOT NULL, time_local TEXT NOT NULL,
				shortwave_radiation REAL, direct_radiation REAL, diffuse_radiation REAL,
				direct_normal_irradiance REAL, shortwave_radiation_clear_sky REAL,
				global_tilted_irradiance REAL, global_tilted_irradiance_east REAL,
				terrestrial_radiation REAL, latitude REAL NOT NULL, longitude REAL NOT NULL,
				elevation_m REAL, timezone TEXT NOT NULL, model TEXT NOT NULL,
				fetched_at_utc TEXT NOT NULL, raw_json TEXT NOT NULL,
				PRIMARY KEY (location_key, time_utc)
			)
		""")
		conn.execute("""
			CREATE TABLE IF NOT EXISTS openmeteo_forecast_snapshots (
				location_key TEXT NOT NULL, fetched_at_utc TEXT NOT NULL,
				time_utc TEXT NOT NULL, time_local TEXT NOT NULL,
				global_tilted_irradiance REAL, global_tilted_irradiance_east REAL,
				PRIMARY KEY (location_key, fetched_at_utc, time_utc)
			)
		""")
		conn.execute("""
			CREATE TABLE IF NOT EXISTS openmeteo_forecast_daily (
				location_key TEXT NOT NULL, date_local TEXT NOT NULL, sunrise_local TEXT,
				sunset_local TEXT, daylight_duration REAL, sunshine_duration REAL,
				shortwave_radiation_sum REAL, latitude REAL NOT NULL, longitude REAL NOT NULL,
				elevation_m REAL, timezone TEXT NOT NULL, model TEXT NOT NULL,
				fetched_at_utc TEXT NOT NULL, raw_json TEXT NOT NULL,
				PRIMARY KEY (location_key, date_local)
			)
		""")
		latest_snapshot = conn.execute(
			"SELECT MAX(fetched_at_utc) FROM openmeteo_forecast_snapshots WHERE location_key = ?",
			(location_key,),
		).fetchone()[0]
		same_forecast = False
		if latest_snapshot:
			previous_snapshot = conn.execute(
				"SELECT time_utc, global_tilted_irradiance, global_tilted_irradiance_east "
				"FROM openmeteo_forecast_snapshots WHERE location_key = ? AND fetched_at_utc = ? "
				"ORDER BY time_utc",
				(location_key, latest_snapshot),
			).fetchall()
			incoming_snapshot = []
			for _, row in hourly_df.iterrows():
				local_time = pd.Timestamp(row["date"])
				incoming_snapshot.append((
					local_time.tz_convert("UTC").isoformat(),
					json_value(row.get("global_tilted_irradiance")),
					json_value(row.get("global_tilted_irradiance_east")),
				))
			previous_snapshot = [
				(pd.Timestamp(row[0]).tz_convert("UTC").isoformat(), row[1], row[2])
				for row in previous_snapshot
			]
			incoming_snapshot.sort(key=lambda row: row[0])
			previous_snapshot.sort(key=lambda row: row[0])
			same_forecast = len(incoming_snapshot) == len(previous_snapshot)
			if same_forecast:
				for incoming_row, previous_row in zip(incoming_snapshot, previous_snapshot):
					if incoming_row[0] != previous_row[0]:
						same_forecast = False
						break
					for incoming_value, previous_value in zip(incoming_row[1:], previous_row[1:]):
						if incoming_value is None or previous_value is None:
							if incoming_value is not None or previous_value is not None:
								same_forecast = False
								break
						elif abs(float(incoming_value) - float(previous_value)) > 1e-9:
							same_forecast = False
							break
					if not same_forecast:
						break
		for _, row in hourly_df.iterrows():
			local_time = pd.Timestamp(row["date"])
			values = {key: json_value(row[key]) for key in hourly_df.columns if key != "date"}
			raw = json.dumps({**metadata, "time_local": local_time.isoformat(), **values}, separators=(",", ":"))
			if not same_forecast:
				conn.execute("""
					INSERT OR IGNORE INTO openmeteo_forecast_snapshots (
						location_key, fetched_at_utc, time_utc, time_local,
						global_tilted_irradiance, global_tilted_irradiance_east
					) VALUES (?, ?, ?, ?, ?, ?)
				""", (
					location_key, fetched_at, local_time.tz_convert("UTC").isoformat(),
					local_time.isoformat(), values.get("global_tilted_irradiance"),
					values.get("global_tilted_irradiance_east"),
				))
			conn.execute("""
				INSERT INTO openmeteo_forecast_hourly (
					location_key, time_utc, time_local, shortwave_radiation, direct_radiation,
					diffuse_radiation, direct_normal_irradiance, shortwave_radiation_clear_sky,
					global_tilted_irradiance, global_tilted_irradiance_east, terrestrial_radiation,
					latitude, longitude, elevation_m, timezone, model, fetched_at_utc, raw_json
				) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(location_key, time_utc) DO UPDATE SET
					time_local=excluded.time_local, shortwave_radiation=excluded.shortwave_radiation,
					direct_radiation=excluded.direct_radiation, diffuse_radiation=excluded.diffuse_radiation,
					direct_normal_irradiance=excluded.direct_normal_irradiance,
					shortwave_radiation_clear_sky=excluded.shortwave_radiation_clear_sky,
					global_tilted_irradiance=excluded.global_tilted_irradiance,
					global_tilted_irradiance_east=excluded.global_tilted_irradiance_east,
					terrestrial_radiation=excluded.terrestrial_radiation,
					fetched_at_utc=excluded.fetched_at_utc, raw_json=excluded.raw_json
			""", (
				location_key, local_time.tz_convert("UTC").isoformat(), local_time.isoformat(),
				*[values.get(key) for key in (
					"shortwave_radiation", "direct_radiation", "diffuse_radiation",
					"direct_normal_irradiance", "shortwave_radiation_clear_sky",
					"global_tilted_irradiance", "global_tilted_irradiance_east", "terrestrial_radiation",
				)], latitude, longitude, elevation, timezone_name, model_name, fetched_at, raw,
			))
		for _, row in daily_df.iterrows():
			local_date = pd.Timestamp(row["date"]).date().isoformat()
			values = {key: json_value(row[key]) for key in daily_df.columns if key != "date"}
			raw = json.dumps({**metadata, "date_local": local_date, **values}, separators=(",", ":"))
			conn.execute("""
				INSERT INTO openmeteo_forecast_daily (
					location_key, date_local, sunrise_local, sunset_local, daylight_duration,
					sunshine_duration, shortwave_radiation_sum, latitude, longitude, elevation_m,
					timezone, model, fetched_at_utc, raw_json
				) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(location_key, date_local) DO UPDATE SET
					sunrise_local=excluded.sunrise_local, sunset_local=excluded.sunset_local,
					daylight_duration=excluded.daylight_duration, sunshine_duration=excluded.sunshine_duration,
					shortwave_radiation_sum=excluded.shortwave_radiation_sum,
					fetched_at_utc=excluded.fetched_at_utc, raw_json=excluded.raw_json
			""", (
				location_key, local_date,
				values.get("sunrise"), values.get("sunset"), values.get("daylight_duration"),
				values.get("sunshine_duration"), values.get("shortwave_radiation_sum"),
				latitude, longitude, elevation, timezone_name, model_name, fetched_at, raw,
			))
	conn.close()
	return fetched_at, not same_forecast


forecast_fetched_at, forecast_revision_saved = save_openmeteo_forecast(
	forecast_minutely_15_df, forecast_daily_df, forecast_response,
)
revision_status = "saved a new forecast revision" if forecast_revision_saved else "unchanged; skipped duplicate revision"
print(
	f"Open-Meteo forecast {revision_status}; refreshed {len(forecast_minutely_15_df)} 15-minute and "
	f"{len(forecast_daily_df)} daily current forecast rows in {DB_PATH.name} "
	f"(fetched {forecast_fetched_at} UTC)."
)


# Fetch the stitched hourly forecast history for the same dates as the satellite archive.
historical_forecast_url = "https://historical-forecast-api.open-meteo.com/v1/forecast"
historical_forecast_hourly_variables = [
	"global_tilted_irradiance", "shortwave_radiation", "direct_radiation",
	"diffuse_radiation", "direct_normal_irradiance", "terrestrial_radiation",
]
historical_forecast_params = {
	"latitude": LOCATION_LATITUDE,
	"longitude": LOCATION_LONGITUDE,
	"start_date": archive_start_date.isoformat(),
	"end_date": archive_end_date.isoformat(),
	"hourly": historical_forecast_hourly_variables,
	"timezone": "Australia/Sydney",
	"tilt": 22,
	"azimuth": 180,
}
historical_forecast_response = openmeteo.weather_api(
	historical_forecast_url, params=historical_forecast_params,
	timeout=OPENMETEO_REQUEST_TIMEOUT_SECONDS,
)[0]
historical_forecast_hourly = historical_forecast_response.Hourly()
historical_forecast_times = pd.date_range(
	start=pd.to_datetime(historical_forecast_hourly.Time(), unit="s", utc=True),
	end=pd.to_datetime(historical_forecast_hourly.TimeEnd(), unit="s", utc=True),
	freq=pd.Timedelta(seconds=historical_forecast_hourly.Interval()), inclusive="left",
).tz_convert(historical_forecast_response.Timezone().decode())
historical_forecast_hourly_df = pd.DataFrame({"date": historical_forecast_times})
for variable_index, variable_name in enumerate(historical_forecast_hourly_variables):
	historical_forecast_hourly_df[variable_name] = (
		historical_forecast_hourly.Variables(variable_index).ValuesAsNumpy()
	)

# Request the east-facing GTI separately to retain the dashboard's 16:4 panel weighting.
historical_forecast_east_params = {
	**historical_forecast_params,
	"hourly": ["global_tilted_irradiance"],
	"azimuth": -90,
}
historical_forecast_east_response = openmeteo.weather_api(
	historical_forecast_url, params=historical_forecast_east_params,
	timeout=OPENMETEO_REQUEST_TIMEOUT_SECONDS,
)[0]
historical_forecast_east_hourly = historical_forecast_east_response.Hourly()
historical_forecast_east_times = pd.date_range(
	start=pd.to_datetime(historical_forecast_east_hourly.Time(), unit="s", utc=True),
	end=pd.to_datetime(historical_forecast_east_hourly.TimeEnd(), unit="s", utc=True),
	freq=pd.Timedelta(seconds=historical_forecast_east_hourly.Interval()), inclusive="left",
).tz_convert(historical_forecast_east_response.Timezone().decode())
historical_forecast_east_df = pd.DataFrame({
	"date": historical_forecast_east_times,
	"global_tilted_irradiance_east": historical_forecast_east_hourly.Variables(0).ValuesAsNumpy(),
})
historical_forecast_hourly_df = historical_forecast_hourly_df.merge(
	historical_forecast_east_df, on="date", how="left", validate="one_to_one",
)


def save_openmeteo_historical_forecast(hourly_df, response):
	latitude = response.Latitude()
	longitude = response.Longitude()
	elevation = response.Elevation()
	timezone_name = response.Timezone().decode()
	model_name = "best_match"
	location_key = f"{latitude:.4f},{longitude:.4f}:historical_forecast:{model_name}"
	fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
	metadata = {
		"latitude": latitude, "longitude": longitude, "elevation_m": elevation,
		"timezone": timezone_name, "model": model_name,
		"north_tilt": 22, "north_azimuth": 180,
		"east_tilt": 22, "east_azimuth": -90,
		"source": "historical-forecast-api",
	}
	columns = [
		"shortwave_radiation", "direct_radiation", "diffuse_radiation",
		"direct_normal_irradiance", "global_tilted_irradiance",
		"global_tilted_irradiance_east", "terrestrial_radiation",
	]
	conn = connect_database(DB_PATH)
	with conn:
		conn.execute("""
			CREATE TABLE IF NOT EXISTS openmeteo_historical_forecast_hourly (
				location_key TEXT NOT NULL, time_utc TEXT NOT NULL, time_local TEXT NOT NULL,
				shortwave_radiation REAL, direct_radiation REAL, diffuse_radiation REAL,
				direct_normal_irradiance REAL, global_tilted_irradiance REAL,
				global_tilted_irradiance_east REAL, terrestrial_radiation REAL,
				latitude REAL NOT NULL, longitude REAL NOT NULL, elevation_m REAL,
				timezone TEXT NOT NULL, model TEXT NOT NULL, fetched_at_utc TEXT NOT NULL,
				raw_json TEXT NOT NULL, PRIMARY KEY (location_key, time_utc)
			)
		""")
		for _, row in hourly_df.iterrows():
			local_time = pd.Timestamp(row["date"])
			values = {key: json_value(row[key]) for key in columns}
			raw = json.dumps(
				{**metadata, "time_local": local_time.isoformat(), **values},
				separators=(",", ":"),
			)
			conn.execute("""
				INSERT INTO openmeteo_historical_forecast_hourly (
					location_key, time_utc, time_local, shortwave_radiation, direct_radiation,
					diffuse_radiation, direct_normal_irradiance, global_tilted_irradiance,
					global_tilted_irradiance_east, terrestrial_radiation, latitude, longitude,
					elevation_m, timezone, model, fetched_at_utc, raw_json
				) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(location_key, time_utc) DO UPDATE SET
					time_local=excluded.time_local,
					shortwave_radiation=excluded.shortwave_radiation,
					direct_radiation=excluded.direct_radiation,
					diffuse_radiation=excluded.diffuse_radiation,
					direct_normal_irradiance=excluded.direct_normal_irradiance,
					global_tilted_irradiance=excluded.global_tilted_irradiance,
					global_tilted_irradiance_east=excluded.global_tilted_irradiance_east,
					terrestrial_radiation=excluded.terrestrial_radiation,
					fetched_at_utc=excluded.fetched_at_utc, raw_json=excluded.raw_json
			""", (
				location_key, local_time.tz_convert("UTC").isoformat(), local_time.isoformat(),
				*[values.get(column) for column in columns],
				latitude, longitude, elevation, timezone_name, model_name, fetched_at, raw,
			))
	conn.close()
	return fetched_at


historical_forecast_fetched_at = save_openmeteo_historical_forecast(
	historical_forecast_hourly_df, historical_forecast_response,
)
print(
	f"Saved {len(historical_forecast_hourly_df)} hourly historical forecast rows "
	f"to {DB_PATH.name} (fetched {historical_forecast_fetched_at} UTC)."
)
