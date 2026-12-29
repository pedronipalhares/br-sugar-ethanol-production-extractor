"""
Brazil Sugar and Ethanol Production Data Extractor

This module extracts fortnightly sugar and ethanol production data from UNICA.
It includes data for crushing volumes, sugar production, and ethanol production by type.
"""

import pandas as pd
import requests as rq
import ssl
import urllib3
import warnings
import logging
import time
import concurrent.futures
from datetime import datetime, timedelta
from pathlib import Path
import os
import sys
from urllib3.util.ssl_ import create_urllib3_context
from bs4 import BeautifulSoup
import re
from urllib.parse import urljoin
import json
import base64

# Add the parent directory to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from import_utils import ensure_datasets_dir, save_dataset

# Offline compatibility
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from offline_io import track_run, record_series  # noqa: E402
OFFLINE_ENABLED = True

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Disable SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.simplefilter(action='ignore', category=FutureWarning)
warnings.filterwarnings("ignore")

# Constants
MAX_RETRIES = 3
RETRY_DELAY = 2  # seconds

class TLSAdapter(rq.adapters.HTTPAdapter):
    """Custom adapter to handle TLS connections with specific SSL context."""
    
    def init_poolmanager(self, *args, **kwargs):
        ctx = create_urllib3_context()
        ctx.check_hostname=True
        ctx.verify_mode = ssl.CERT_REQUIRED
        kwargs['ssl_context'] = ctx
        return super(TLSAdapter, self).init_poolmanager(*args, **kwargs)

class BrazilSugarEthanolProductionExtractor:
    """Extractor for Brazilian sugar and ethanol production data from UNICA"""
    
    def __init__(self):
        """Initialize the extractor"""
        self.crushing_filename = 'BR_CRUSHING_VOLUMES_FORTNIGHTLY.csv'
        self.sugar_filename = 'BR_SUGAR_PRODUCTION_FORTNIGHTLY.csv'
        self.ethanol_filename = 'BR_ETHANOL_PRODUCTION_FORTNIGHTLY.csv'
        self.session = self._setup_session()
        # Candidate listing pages that usually contain the dynamic download link
        self.listing_pages = [
            'https://unicadata.com.br/listagem.php?idMn=169&idioma=1',
            'https://unicadata.com.br/listagem.php?idMn=169',
            # Additional sections that often contain the 'Dados' Excel link
            'https://unicadata.com.br/listagem.php?idMn=165&idioma=1',
            'https://unicadata.com.br/listagem.php?idMn=165',
            'https://unicadata.com.br/listagem.php?idMn=167&idioma=1',
            'https://unicadata.com.br/listagem.php?idMn=167'
        ]
        # Fallback page ids to sweep if the above do not present an Excel link
        self.listing_page_sweep = [
            165, 167, 163, 166, 168, 170, 171, 172, 173, 174, 175, 176, 63
        ]
        # Power BI public report resource key (stable) for UNICA Acompanhamento de Safra
        # If this ever changes, we can also decode it from the iframe r= token if needed
        self.powerbi_resource_key = __import__('os').getenv('UNICA_REPORT_KEY')
        # Discover the latest download URL dynamically to avoid hardcoding idM (PowerBI first, then HTML)
        self.url = self._discover_download_url_from_powerbi() or self._discover_latest_download_url()
        self._last_referer = None
        
        # Product mappings
        self.product_mappings = {
            'E_A': 'Anhydrous ethanol',
            'E_H': 'Hydrous ethanol'
        }
    
    def _setup_session(self) -> rq.Session:
        """Set up a requests session with custom TLS adapter"""
        session = rq.Session()
        session.mount('https://', TLSAdapter())
        # Be polite and look like a browser; UNICA sometimes blocks default agents
        session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36',
            'Accept-Language': 'pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7'
        })
        return session

    def _disposition_is_excel(self, url: str, referer: str | None = None) -> bool:
        """HEAD a download_media link and decide if it serves an Excel file.

        UNICA serves everything as Content-Type: application/octet-stream, so the
        only reliable type signal is the filename in Content-Disposition. The
        latest media id can be a PDF report; we must skip those.
        """
        try:
            headers = {}
            if referer:
                headers['Referer'] = referer
            h = self.session.head(url, allow_redirects=True, timeout=15, verify=True, headers=headers)
            cd = h.headers.get('Content-Disposition', '').lower()
            if '.pdf' in cd:
                return False
            return '.xlsx' in cd or '.xls' in cd
        except Exception:
            return False

    @staticmethod
    def _idm(url: str) -> int:
        m = re.search(r"idM=(\d+)", url)
        return int(m.group(1)) if m else -1

    def _discover_download_url_from_powerbi(self) -> str | None:
        """Use the public Power BI report to find the current UNICA Excel link.

        Steps:
        - Call Power BI public modelsAndExploration endpoint for the report resource key
        - Parse all visual containers' config payloads to find a webUrl that matches
          https://unicadata.com.br/download_media.php?idM=XXXX
        - Return the first matching URL
        """
        try:
            k = self.powerbi_resource_key
            if not k:
                return None
            api = f'https://wabi-brazil-south-api.analysis.windows.net/public/reports/{k}/modelsAndExploration?preferReadOnlySession=true'
            headers = {
                'User-Agent': self.session.headers.get('User-Agent', 'Mozilla/5.0'),
                'Accept': 'application/json, text/plain, */*',
                'Origin': 'https://app.powerbi.com',
                'Referer': 'https://app.powerbi.com/',
                'X-PowerBI-ResourceKey': k,
            }
            resp = self.session.get(api, headers=headers, timeout=20, verify=True)
            if resp.status_code != 200:
                logger.warning(f"PowerBI API returned {resp.status_code}")
                return None
            data = resp.json()
            exploration = data.get('exploration') or {}
            sections = exploration.get('sections') or []
            pattern = re.compile(r"https://unicadata\.com\.br/download_media\.php\?idM=\d+")
            found: set[str] = set()
            for sec in sections:
                for vc in sec.get('visualContainers', []) or []:
                    cfg = vc.get('config')
                    if not cfg:
                        continue
                    found.update(pattern.findall(cfg))
                    try:
                        cfg_json = json.loads(cfg)
                        found.update(pattern.findall(json.dumps(cfg_json)))
                    except Exception:
                        continue

            if not found:
                logger.warning("PowerBI response parsed but no UNICA download link found in visual configs")
                return None

            # The newest media id can be a PDF report; pick the highest idM that
            # actually serves an Excel file.
            for url in sorted(found, key=self._idm, reverse=True):
                if self._disposition_is_excel(url, referer='https://app.powerbi.com/'):
                    logger.info(f"Discovered latest UNICA Excel link via PowerBI: {url}")
                    self._last_referer = 'https://app.powerbi.com/'
                    return url
            logger.warning("PowerBI links found but none served an Excel file; falling back to HTML discovery")
            return None
        except Exception as e:
            logger.warning(f"PowerBI discovery failed: {e}")
            return None

    def _discover_latest_download_url(self) -> str:
        """Discover the most recent UNICA download link from listing pages.

        Strategy:
        - Fetch known listing pages that show the Centro-Sul 'Dados' card.
        - Parse all anchors whose href contains 'download_media.php?idM='. 
        - Choose the link with the highest numeric idM (latest upload tends to have larger id).
        - Return absolute URL. If nothing is found, raise a clear error.
        """
        candidate_links = []
        page_used_for_referer = None
        for page_url in self.listing_pages:
            try:
                resp = self.session.get(page_url, timeout=15, verify=True)
                if resp.status_code != 200:
                    logger.warning(f"Listing page not reachable ({resp.status_code}): {page_url}")
                    continue
                soup = BeautifulSoup(resp.text, 'html.parser')
                for a in soup.find_all('a', href=True):
                    href = a['href']
                    if 'download_media.php' in href and 'idM=' in href:
                        full_url = urljoin(resp.url, href)
                        candidate_links.append(full_url)
                        page_used_for_referer = resp.url
            except Exception as e:
                logger.warning(f"Error reading listing page {page_url}: {e}")
                continue

        if not candidate_links:
            # As a last resort, try to find the pattern directly in the HTML string with regex
            for page_url in self.listing_pages:
                try:
                    resp = self.session.get(page_url, timeout=15, verify=True)
                    if resp.status_code != 200:
                        continue
                    matches = re.findall(r"download_media\.php\?idM=\d+", resp.text)
                    for m in matches:
                        candidate_links.append(urljoin(resp.url, m))
                        page_used_for_referer = resp.url
                except Exception:
                    continue

        # Sweep through additional likely listing pages to find Excel links as well
        for idmn in self.listing_page_sweep:
            try:
                page_url = f"https://unicadata.com.br/listagem.php?idMn={idmn}&idioma=1"
                resp = self.session.get(page_url, timeout=12, verify=True)
                if resp.status_code != 200:
                    continue
                matches = re.findall(r"download_media\.php\?idM=\d+", resp.text)
                for m in matches:
                    candidate_links.append(urljoin(resp.url, m))
                    page_used_for_referer = resp.url
            except Exception:
                continue

        if not candidate_links:
            raise RuntimeError(
                "Could not locate UNICA download link on listing pages. "
                "Please verify the listing URL or site structure."
            )

        def extract_id(link: str) -> int:
            m = re.search(r"idM=(\d+)", link)
            return int(m.group(1)) if m else -1

        # UNICA serves every file as application/octet-stream, so Content-Type is
        # useless for distinguishing the Excel data file from the PDF report. The
        # only reliable signal is the filename in Content-Disposition, which the
        # helper checks. Pick the highest-idM link that actually serves Excel.
        for link in sorted(candidate_links, key=extract_id, reverse=True):
            if self._disposition_is_excel(link, referer=page_used_for_referer):
                self._last_referer = page_used_for_referer
                logger.info(f"Discovered latest UNICA Excel link: {link}")
                return link

        # No verified Excel link; fall back to the newest candidate and let the
        # caller surface a clear error if it is not a workbook.
        chosen = max(candidate_links, key=extract_id)
        self._last_referer = page_used_for_referer
        logger.warning(f"No verified Excel link found; falling back to newest candidate: {chosen}")
        return chosen
    
    def _fetch_data(self) -> pd.DataFrame:
        """Fetch data from UNICA website"""
        try:
            logger.info("Fetching sugar and ethanol production data from UNICA")
            
            # Download the Excel file (pass referer if we discovered one)
            headers = {}
            if getattr(self, '_last_referer', None):
                headers['Referer'] = self._last_referer
            response = self.session.get(self.url, verify=True, headers=headers)
            response.raise_for_status()
            
            # Create a BytesIO object from the response content
            excel_buffer = pd.io.common.BytesIO(response.content)
            
            # Read the different sheets (engine None lets pandas select; fall back to openpyxl)
            try:
                crushing = pd.read_excel(excel_buffer, sheet_name='TB_MOAGEM')
                sugar = pd.read_excel(excel_buffer, sheet_name='TB_PROD_ACUCAR')
                a_ethanol = pd.read_excel(excel_buffer, sheet_name='TB_PROD_EA')
                h_ethanol = pd.read_excel(excel_buffer, sheet_name='TB_PROD_EH')
                c_ethanol = pd.read_excel(excel_buffer, sheet_name='TB_PROD_EM')
            except ValueError:
                excel_buffer.seek(0)
                crushing = pd.read_excel(excel_buffer, sheet_name='TB_MOAGEM', engine='openpyxl')
                excel_buffer.seek(0)
                sugar = pd.read_excel(excel_buffer, sheet_name='TB_PROD_ACUCAR', engine='openpyxl')
                excel_buffer.seek(0)
                a_ethanol = pd.read_excel(excel_buffer, sheet_name='TB_PROD_EA', engine='openpyxl')
                excel_buffer.seek(0)
                h_ethanol = pd.read_excel(excel_buffer, sheet_name='TB_PROD_EH', engine='openpyxl')
                excel_buffer.seek(0)
                c_ethanol = pd.read_excel(excel_buffer, sheet_name='TB_PROD_EM', engine='openpyxl')
            
            logger.info("Successfully fetched data from all sheets")
            return {
                'crushing': crushing,
                'sugar': sugar,
                'a_ethanol': a_ethanol,
                'h_ethanol': h_ethanol,
                'c_ethanol': c_ethanol
            }
            
        except Exception as e:
            logger.error(f"Error fetching data: {str(e)}")
            raise
    
    def _process_crushing_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """Process the crushing data"""
        try:
            # Drop rows with NaN values
            df = df.dropna()
            
            # Filter for national data (COD_REGIÃO == 1)
            df = df.loc[df['COD_REGIÃO'] == 1]
            
            # Extract fortnight number
            df['Fortnight'] = df.QUINZENA.str[:1]
            df['Fortnight'] = df['Fortnight'].astype(int)
            
            # Calculate reference date (day before release date)
            df['Reference_Date'] = df['DATA_PUBLICACAO'] - pd.to_timedelta(1, unit='d')
            
            # Drop unnecessary columns
            df = df.drop(columns=['COD_MP', 'COD_REGIÃO'])
            
            # Rename columns
            df = df.rename({
                'DATA_PUBLICACAO': 'Release_Date',
                'SAFRA': 'Harvest',
                'QUINZENAL': 'Crushing_tons'
            }, axis=1)
            
            # Select and reorder columns
            df = df.loc[:, ['Reference_Date', 'Fortnight', 'Harvest', 'Crushing_tons']]
            
            # Convert date to datetime
            df['Reference_Date'] = pd.to_datetime(df['Reference_Date'])
            
            # Convert crushing volume to integer
            df['Crushing_tons'] = df['Crushing_tons'].astype(int)
            
            # Sort by date
            df = df.sort_values('Reference_Date')
            
            # Reset index
            df = df.reset_index(drop=True)
            
            logger.info(f"Successfully processed crushing data with {len(df)} records")
            return df
            
        except Exception as e:
            logger.error(f"Error processing crushing data: {str(e)}")
            raise
    
    def _process_sugar_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """Process the sugar production data"""
        try:
            # Drop rows with NaN values
            df = df.dropna()
            
            # Filter for national data (COD_REGIÃO == 1)
            df = df.loc[df['COD_REGIÃO'] == 1]
            
            # Extract fortnight number
            df['Fortnight'] = df.QUINZENA.str[:1]
            df['Fortnight'] = df['Fortnight'].astype(int)
            
            # Calculate reference date (day before release date)
            df['Reference_Date'] = df['DATA_PUBLICACAO'] - pd.to_timedelta(1, unit='d')
            
            # Drop unnecessary columns
            df = df.drop(columns=['COD_MP', 'COD_REGIÃO'])
            
            # Rename columns
            df = df.rename({
                'DATA_PUBLICACAO': 'Release_Date',
                'SAFRA': 'Harvest',
                'QUINZENAL': 'Production_tons'
            }, axis=1)
            
            # Select and reorder columns
            df = df.loc[:, ['Reference_Date', 'Fortnight', 'Harvest', 'Production_tons']]
            
            # Convert date to datetime
            df['Reference_Date'] = pd.to_datetime(df['Reference_Date'])
            
            # Convert production volume to integer
            df['Production_tons'] = df['Production_tons'].astype(int)
            
            # Sort by date
            df = df.sort_values('Reference_Date')
            
            # Reset index
            df = df.reset_index(drop=True)
            
            logger.info(f"Successfully processed sugar data with {len(df)} records")
            return df
            
        except Exception as e:
            logger.error(f"Error processing sugar data: {str(e)}")
            raise
    
    def _process_ethanol_data(self, df: pd.DataFrame, input_type: str) -> pd.DataFrame:
        """Process the ethanol production data"""
        try:
            # Drop rows with NaN values
            df = df.dropna()
            
            # Filter for national data (COD_REGIÃO == 1)
            df = df.loc[df['COD_REGIÃO'] == 1]
            
            # Extract fortnight number
            df['Fortnight'] = df.QUINZENA.str[:1]
            df['Fortnight'] = df['Fortnight'].astype(int)
            
            # Calculate reference date (day before release date)
            df['Reference_Date'] = df['DATA_PUBLICACAO'] - pd.to_timedelta(1, unit='d')
            
            # Add input type
            df.insert(9, 'Input', input_type)
            
            # Drop unnecessary columns
            df = df.drop(columns=['COD_MP', 'COD_REGIÃO'])
            
            # Rename columns
            df = df.rename({
                'DATA_PUBLICACAO': 'Release_Date',
                'SAFRA': 'Harvest',
                'COD_PRODUTO': 'Product',
                'QUINZENAL': 'Production_m3'
            }, axis=1)
            
            # Select and reorder columns
            df = df.loc[:, ['Reference_Date', 'Fortnight', 'Input', 'Product', 'Harvest', 'Production_m3']]
            
            # Convert date to datetime
            df['Reference_Date'] = pd.to_datetime(df['Reference_Date'])
            
            # Convert production volume to integer
            df['Production_m3'] = df['Production_m3'].astype(int)
            
            # Map product codes to names
            df['Product'] = df['Product'].replace(self.product_mappings)
            
            # Sort by date
            df = df.sort_values('Reference_Date')
            
            # Reset index
            df = df.reset_index(drop=True)
            
            logger.info(f"Successfully processed {input_type} ethanol data with {len(df)} records")
            return df
            
        except Exception as e:
            logger.error(f"Error processing {input_type} ethanol data: {str(e)}")
            raise
    
    def _save_data(self, df: pd.DataFrame, filename: str) -> None:
        """Save the processed data to CSV file"""
        try:
            if df is None or df.empty:
                logger.error(f"No data to save for {filename}")
                return
                
            # Get the datasets directory
            datasets_dir = ensure_datasets_dir()
            
            # Save data with UTF-8 encoding
            file_path = datasets_dir / filename
            save_dataset(df, file_path, index=False, encoding='utf-8-sig')
            logger.info(f"Saved data to {file_path}")
            
        except Exception as e:
            logger.error(f"Error saving data to {filename}: {str(e)}")
    
    def extract(self) -> dict:
        """Main method to extract and process data"""
        try:
            logger.info("Starting Brazilian sugar and ethanol production data extraction")
            
            # Fetch data
            data = self._fetch_data()
            
            # Process crushing data
            crushing_df = self._process_crushing_data(data['crushing'])
            
            # Process sugar data
            sugar_df = self._process_sugar_data(data['sugar'])
            
            # Process ethanol data
            a_ethanol_df = self._process_ethanol_data(data['a_ethanol'], 'Sugarcane')
            h_ethanol_df = self._process_ethanol_data(data['h_ethanol'], 'Sugarcane')
            c_ethanol_df = self._process_ethanol_data(data['c_ethanol'], 'Corn')
            
            # Combine ethanol data
            ethanol_df = pd.concat([a_ethanol_df, h_ethanol_df, c_ethanol_df])
            
            # Save data
            self._save_data(crushing_df, self.crushing_filename)
            self._save_data(sugar_df, self.sugar_filename)
            self._save_data(ethanol_df, self.ethanol_filename)
            
            # Log the latest date
            max_date = ethanol_df.Reference_Date.max()
            logger.info(f"Successfully extracted data up to {max_date}")
            
            return {
                'crushing': crushing_df,
                'sugar': sugar_df,
                'ethanol': ethanol_df
            }
            
        except Exception as e:
            logger.error(f"Failed to extract Brazilian sugar and ethanol production data: {str(e)}")
            raise

def run():
    """Entry point with Offline compatibility wrapper."""
    with track_run("br_sugar_ethanol_production") as stats:
        extractor = BrazilSugarEthanolProductionExtractor()
        data = extractor.extract()

        # Crushing: dims = {fortnight, harvest}
        crushing_db = data["crushing"].assign(
            date=pd.to_datetime(data["crushing"]["Reference_Date"]).dt.date,
            value=data["crushing"]["Crushing_tons"].astype(float),
            dims=data["crushing"].apply(
                lambda r: {"fortnight": int(r["Fortnight"]), "harvest": str(r["Harvest"])},
                axis=1,
            ),
        )[["date", "value", "dims"]].dropna(subset=["value"])
        r1 = record_series(crushing_db, series_id="BR_CRUSHING_VOLUMES_FORTNIGHTLY", run_id=stats["run_id"])

        # Sugar production: dims = {fortnight, harvest}
        sugar_db = data["sugar"].assign(
            date=pd.to_datetime(data["sugar"]["Reference_Date"]).dt.date,
            value=data["sugar"]["Production_tons"].astype(float),
            dims=data["sugar"].apply(
                lambda r: {"fortnight": int(r["Fortnight"]), "harvest": str(r["Harvest"])},
                axis=1,
            ),
        )[["date", "value", "dims"]].dropna(subset=["value"])
        r2 = record_series(sugar_db, series_id="BR_SUGAR_PRODUCTION_FORTNIGHTLY", run_id=stats["run_id"])

        # Ethanol production: dims = {fortnight, harvest, input, product}
        eth = data["ethanol"]
        ethanol_db = eth.assign(
            date=pd.to_datetime(eth["Reference_Date"]).dt.date,
            value=eth["Production_m3"].astype(float),
            dims=eth.apply(
                lambda r: {
                    "fortnight": int(r["Fortnight"]),
                    "harvest": str(r["Harvest"]),
                    "input": str(r["Input"]),
                    "product": str(r["Product"]),
                },
                axis=1,
            ),
        )[["date", "value", "dims"]].dropna(subset=["value"])
        r3 = record_series(ethanol_db, series_id="BR_ETHANOL_PRODUCTION_FORTNIGHTLY", run_id=stats["run_id"])

        for r in (r1, r2, r3):
            stats["rows_written"] += r.rows_written
            stats["rows_added"]   += r.rows_added
            stats["rows_revised"] += r.rows_revised

        logger.info(
            f"Offline: crushing wrote {r1.rows_written}, sugar wrote {r2.rows_written}, "
            f"ethanol wrote {r3.rows_written}"
        )
        return data


def main():
    """Backwards-compatible alias for run()."""
    return run()


if __name__ == "__main__":
    run()