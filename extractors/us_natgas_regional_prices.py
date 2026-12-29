"""
Regional natural gas prices for the North American nitrogen cost curve.

Two outputs:

US_NATGAS_HENRY_HUB_SPOT_DAILY  (daily, USD/MMBtu, 1997+)
    EIA v2 natural-gas/pri/fut, series RNGWHHD: Henry Hub spot price.
    Not the same series as US_NATGAS_HENRY_HUB_M1 (Bloomberg NG1 front-month
    futures, a separate Bloomberg dataset).

US_NATGAS_REGIONAL_PRICES  (monthly, long format)
    * Henry Hub spot, monthly average   EIA natural-gas/pri/fut RNGWHHD (monthly)
    * State industrial price, $/Mcf     EIA natural-gas/pri/sum process PIN
    * State citygate price, $/Mcf       EIA natural-gas/pri/sum process PG1
      for the states where CF Industries (and peers) run ammonia plants:
      LA (Donaldsonville), OK (Verdigris, Woodward), IA (Port Neal),
      MS (Yazoo City), plus IL (Chicago / Midwest), TX and the US average.
    * Alberta natural gas price, CAD/GJ  Alberta Economic Dashboard API
      (api.economicdata.alberta.ca, table NaturalGasPrices, Type=NatGas),
      no key needed, monthly from 1988. The page does not state the price
      basis; it is the provincial Alberta market (AECO-area) gas price, the
      relevant benchmark for CF's Medicine Hat plant.

Hub coverage gaps (checked 2026-10): the EIA API carries Henry Hub only.
Regional daily hub prices (Chicago Citygate, OGT / Panhandle / Mid-Continent,
Dawn) are licensed from NGI / Platts / ICE, and EIA's republished ICE files stop
for natural gas in 2017. Dawn has no free machine-readable source. The state
industrial price is used here as the plant-gate regional proxy instead.

Columns (monthly file):
    date             first day of the month
    Region           LA / OK / IA / MS / IL / TX / US / AB
    Measure          Henry Hub spot (monthly avg) / Industrial price /
                     Citygate price / Alberta gas price
    Currency, Unit   USD $/MMBtu, USD $/Mcf, CAD $/GJ
    value            in Unit, as published
    value_per_mmbtu  same currency, per MMBtu: $/Mcf / 1.037 (EIA average heat
                     content, 1,037 Btu/cf) and CAD/GJ * 1.055056
    source_series    EIA series id, or the Alberta API table

Usage:
    python extractors/us_natgas_regional_prices.py --csv-only   # CSVs only
    python extractors/us_natgas_regional_prices.py              # pipeline entry (CSVs + offline_io hook)
"""
import logging
import os
import sys
import time
from io import BytesIO
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

from import_utils import save_dataset

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

load_dotenv(Path(__file__).resolve().parent.parent / '.env')

EIA_BASE = 'https://api.eia.gov/v2'
EIA_WORKBOOKS = 'https://www.eia.gov/dnav/ng'
ALBERTA_URL = 'https://api.economicdata.alberta.ca/data'
PAGE = 5000

DAILY_ID = 'US_NATGAS_HENRY_HUB_SPOT_DAILY'
MONTHLY_ID = 'US_NATGAS_REGIONAL_PRICES'

STATES = {'SLA': 'LA', 'SOK': 'OK', 'SIA': 'IA', 'SMS': 'MS', 'SIL': 'IL', 'STX': 'TX', 'NUS': 'US'}
PROCESSES = {'PIN': 'Industrial price', 'PG1': 'Citygate price'}

MCF_TO_MMBTU = 1.037      # EIA average heat content of US natural gas
GJ_PER_MMBTU = 1.055056


def _eia_key():
    key = os.getenv('EIA_API_KEY')
    if not key:
        raise SystemExit('EIA_API_KEY not set (expected in data-extractors/.env)')
    return key


def _get(url, params, retries=3):
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(url, params=params, timeout=120)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001  (message may echo the key-bearing URL)
            logger.warning(f'{url.split("?")[0]}: attempt {attempt} failed ({type(e).__name__})')
            if attempt == retries:
                raise RuntimeError(f'request to {url.split("?")[0]} failed') from None
            time.sleep(5 * attempt)


def eia_rows(route, frequency, facets):
    """All rows for an EIA v2 data route, paginated."""
    key = _eia_key()
    out, offset = [], 0
    while True:
        params = [('api_key', key), ('frequency', frequency), ('data[0]', 'value'),
                  ('sort[0][column]', 'period'), ('sort[0][direction]', 'asc'),
                  ('offset', str(offset)), ('length', str(PAGE))]
        for k, vals in facets.items():
            params += [(f'facets[{k}][]', v) for v in vals]
        resp = _get(f'{EIA_BASE}/{route}/data/', params)['response']
        rows = resp.get('data', [])
        out += rows
        total = int(resp.get('total', 0))
        offset += len(rows)
        if not rows or offset >= total:
            break
    logger.info(f'EIA {route} {frequency} {facets}: {len(out)} rows')
    return out


def workbook_prices(path, series, unit_label):
    response = requests.get(f'{EIA_WORKBOOKS}/{path}', timeout=45)
    response.raise_for_status()
    sheet = pd.read_excel(BytesIO(response.content), sheet_name='Data 1', header=None)
    if sheet.iat[1, 0] != 'Sourcekey' or sheet.iat[2, 0] != 'Date':
        raise ValueError(f'Unexpected EIA workbook layout for {path}')
    dates = pd.to_datetime(sheet.iloc[3:, 0], errors='raise')
    prices = {}
    for key in series:
        columns = sheet.columns[sheet.iloc[1].eq(key)]
        if len(columns) != 1 or unit_label not in str(sheet.at[2, columns[0]]):
            raise ValueError(f'Missing EIA series or unexpected units for {key}')
        prices[key] = pd.to_numeric(sheet.loc[3:, columns[0]], errors='coerce')
        if prices[key].notna().sum() == 0:
            raise ValueError(f'EIA workbook has no observations for {key}')
    return pd.DataFrame(prices).assign(date=dates)


def henry_hub_rows(frequency):
    if os.getenv('EIA_API_KEY'):
        frame = pd.DataFrame(eia_rows('natural-gas/pri/fut', frequency, {'series': ['RNGWHHD']}))
        frame['date'] = pd.to_datetime(frame['period'])
        frame['value'] = pd.to_numeric(frame['value'], errors='coerce')
        return frame[['date', 'value']]
    logger.info('Reading the public EIA Henry Hub %s workbook', frequency)
    return workbook_prices(f'hist_xls/rngwhhd{frequency[0]}.xls', ['RNGWHHD'],
                           'Dollars per Million Btu').rename(columns={'RNGWHHD': 'value'})


def henry_hub_daily():
    out = henry_hub_rows('daily').rename(columns={'value': 'henry_hub_spot_usd_mmbtu'})
    return out.dropna().drop_duplicates('date', keep='last').sort_values('date').reset_index(drop=True)


def henry_hub_monthly():
    df = henry_hub_rows('monthly')
    return pd.DataFrame({
        'date': df['date'].dt.to_period('M').dt.to_timestamp(),
        'Region': 'US', 'Measure': 'Henry Hub spot (monthly avg)',
        'Currency': 'USD', 'Unit': 'USD/MMBtu',
        'value': df['value'], 'source_series': 'RNGWHHD',
    })


def state_prices():
    if not os.getenv('EIA_API_KEY'):
        frames = []
        for area, region in STATES.items():
            series = {f'N3035{region}3': 'Industrial price', f'N3050{region}3': 'Citygate price'}
            prices = workbook_prices(f'xls/ng_pri_sum_dcu_{area.lower()}_m.xls', series,
                                     'Dollars per Thousand Cubic Feet')
            long = prices.melt(id_vars='date', var_name='source_series')
            frames.append(long.assign(date=long['date'].dt.to_period('M').dt.to_timestamp(),
                                      Region=region, Measure=long['source_series'].map(series),
                                      Currency='USD', Unit='USD/Mcf'))
        return pd.concat(frames, ignore_index=True)
    df = pd.DataFrame(eia_rows('natural-gas/pri/sum', 'monthly',
                               {'duoarea': list(STATES), 'process': list(PROCESSES)}))
    units = set(df['units'].dropna())
    if units != {'$/MCF'}:
        logger.warning(f'Unexpected EIA state price units: {units}')
    return pd.DataFrame({
        'date': pd.to_datetime(df['period'] + '-01'),
        'Region': df['duoarea'].map(STATES),
        'Measure': df['process'].map(PROCESSES),
        'Currency': 'USD', 'Unit': 'USD/Mcf',
        'value': pd.to_numeric(df['value'], errors='coerce'),
        'source_series': df['series'],
    })


def alberta_prices():
    rows = _get(ALBERTA_URL, {'table': 'NaturalGasPrices', 'Type': 'NatGas'})
    df = pd.DataFrame(rows)
    df.columns = [c.strip() for c in df.columns]  # the API ships a 'Type ' key
    units = set(df['Unit'].dropna())
    if units != {'$CDN/GJ'}:
        logger.warning(f'Unexpected Alberta units: {units}')
    logger.info(f'Alberta NaturalGasPrices: {len(df)} rows')
    return pd.DataFrame({
        'date': pd.to_datetime(df['Date']).dt.to_period('M').dt.to_timestamp(),
        'Region': 'AB', 'Measure': 'Alberta gas price',
        'Currency': 'CAD', 'Unit': 'CAD/GJ',
        'value': pd.to_numeric(df['Value'], errors='coerce'),
        'source_series': 'economicdata.alberta.ca NaturalGasPrices/NatGas',
    })


def per_mmbtu(row):
    if row['Unit'] == 'USD/Mcf':
        return row['value'] / MCF_TO_MMBTU
    if row['Unit'] == 'CAD/GJ':
        return row['value'] * GJ_PER_MMBTU
    return row['value']


def build_monthly():
    parts = [henry_hub_monthly(), state_prices(), alberta_prices()]
    df = pd.concat(parts, ignore_index=True).dropna(subset=['date', 'value'])
    df['value_per_mmbtu'] = df.apply(per_mmbtu, axis=1).round(4)
    df = (df.drop_duplicates(subset=['date', 'Region', 'Measure'], keep='last')
            .sort_values(['Region', 'Measure', 'date']).reset_index(drop=True))
    df['date'] = df['date'].dt.strftime('%Y-%m-%d')
    return df[['date', 'Region', 'Measure', 'Currency', 'Unit', 'value', 'value_per_mmbtu', 'source_series']]


def extract():
    daily = henry_hub_daily()
    out = daily.assign(date=daily['date'].dt.strftime('%Y-%m-%d'))
    monthly = build_monthly()
    p = save_dataset(out, f'{DAILY_ID}.csv', index=False)
    logger.info(f'Saved {len(out)} rows to {p}; {out["date"].min()} -> {out["date"].max()}')

    p = save_dataset(monthly, f'{MONTHLY_ID}.csv', index=False)
    logger.info(f'Saved {len(monthly)} rows to {p}; {monthly["date"].min()} -> {monthly["date"].max()}')
    return out, monthly


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from offline_io import track_run, record_series  # noqa: E402

    with track_run('us_natgas_regional_prices') as stats:
        daily, monthly = extract()
        jobs = [
            (daily.assign(date=pd.to_datetime(daily['date']).dt.date,
                          value=daily['henry_hub_spot_usd_mmbtu'])[['date', 'value']], DAILY_ID),
        ]
        m = monthly.assign(date=pd.to_datetime(monthly['date']).dt.date)
        m['dims'] = m.apply(lambda r: {'region': r['Region'], 'measure': r['Measure'], 'unit': r['Unit']}, axis=1)
        jobs.append((m[['date', 'value', 'dims']], MONTHLY_ID))
        for db, sid in jobs:
            res = record_series(db, series_id=sid, run_id=stats['run_id'])
            stats['rows_written'] += res.rows_written
            stats['rows_added'] += res.rows_added
            stats['rows_revised'] += res.rows_revised
        return daily, monthly


if __name__ == '__main__':
    if '--csv-only' in sys.argv:
        extract()
    else:
        run()
