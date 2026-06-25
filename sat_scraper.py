import os
import time
import json
import csv
import threading
import argparse
import re
import logging
from datetime import datetime
import requests
from bs4 import BeautifulSoup
import concurrent.futures

DEFAULT_EXPECTED_COUNTS = {
    "2022": 992,
    "2023": 726,
    "2024": 530,
    "2025": 433,
}

class SATScraper:
    def __init__(
        self,
        output_dir="exports",
        max_workers=8,
        bench="1",
        request_delay=1.0,
        missing_case_gap=100,
        disposed_only=False,
        limit=None,
        expected_counts=None,
    ):
        self.base_url = "https://satweb.sat.gov.in/case-status"
        self.search_url = "https://satweb.sat.gov.in/get-case-status"
        self.history_url = "https://satweb.sat.gov.in/get-case-history"
        self.bench = str(bench)
        self.request_delay = max(0.0, float(request_delay))
        self.missing_case_gap = max(1, int(missing_case_gap))
        self.disposed_only = disposed_only
        self.limit = limit if limit is None else max(1, int(limit))
        self.expected_counts = expected_counts or {}
        self.saved_this_run = 0
        self.global_stop_event = threading.Event()
        
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": self.base_url
        }
        self.ajax_headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": self.base_url,
            "X-Requested-With": "XMLHttpRequest"
        }
        
        self.output_dir = output_dir
        os.makedirs(self.output_dir, exist_ok=True)
        
        self.json_file = os.path.join(self.output_dir, "sat_cases.json")
        self.csv_file = os.path.join(self.output_dir, "sat_cases.csv")
        self.log_file = os.path.join(self.output_dir, "sat_scraper.log")
        self.audit_csv_file = os.path.join(self.output_dir, "audit_report.csv")
        self.audit_json_file = os.path.join(self.output_dir, "audit_report.json")
        self.audit_md_file = os.path.join(self.output_dir, "audit_report.md")
        self.csv_columns = [
            "case_id",
            "appeal_no",
            "case_type",
            "filing_date",
            "disposal_date",
            "case_status",
            "listing_date_count",
            "petitioners",
            "respondents",
            "scraped_on",
        ]
        
        self.file_lock = threading.Lock()
        self.audit_lock = threading.Lock()
        self.case_id_lock = threading.Lock()
        self.max_workers = max(1, int(max_workers))
        self.scraped_cases = []
        self.highest_cases = {}
        self.case_ids = set()
        self.run_started_at = datetime.now()
        self.audit = {
            "started_at": self.run_started_at.isoformat(timespec="seconds"),
            "completed_at": "",
            "output_dir": self.output_dir,
            "expected_counts": self.expected_counts,
            "years": {},
            "errors": [],
        }
        self.logger = self._build_logger()
        
        # Load existing JSON data if any to resume/append properly
        self._load_existing_data()

    def _build_logger(self):
        logger = logging.getLogger(f"SATScraper.{id(self)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False

        if not logger.handlers:
            handler = logging.FileHandler(self.log_file, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)

        return logger

    def _log(self, level, message):
        print(message)
        getattr(self.logger, level.lower())(message)

    def _audit_year(self, year):
        year_key = str(year)
        if year_key not in self.audit["years"]:
            self.audit["years"][year_key] = {
                "searched": 0,
                "found": 0,
                "saved": 0,
                "highest_found_case_no": 0,
                "last_checked_case_no": 0,
                "first_appeal_no": "",
                "last_appeal_no": "",
                "stop_reason": "",
                "errors": 0,
            }
        return self.audit["years"][year_key]

    def _record_search(self, year, case_no):
        with self.audit_lock:
            year_audit = self._audit_year(year)
            year_audit["searched"] += 1
            year_audit["last_checked_case_no"] = max(year_audit["last_checked_case_no"], case_no)

    def _record_found(self, year, case_no, appeal_no):
        with self.audit_lock:
            year_audit = self._audit_year(year)
            year_audit["found"] += 1
            year_audit["highest_found_case_no"] = max(year_audit["highest_found_case_no"], case_no)
            if not year_audit["first_appeal_no"]:
                year_audit["first_appeal_no"] = appeal_no
            year_audit["last_appeal_no"] = appeal_no

    def _record_saved(self, appeal_no):
        year = self._appeal_year(appeal_no)
        with self.audit_lock:
            year_audit = self._audit_year(year)
            year_audit["saved"] += 1

    def _record_stop(self, year, reason):
        with self.audit_lock:
            year_audit = self._audit_year(year)
            if not year_audit["stop_reason"]:
                year_audit["stop_reason"] = reason

    def _record_error(self, year, case_no, message):
        error_record = {
            "year": str(year) if year is not None else "",
            "case_no": str(case_no) if case_no is not None else "",
            "message": message,
        }
        with self.audit_lock:
            self.audit["errors"].append(error_record)
            if year is not None:
                self._audit_year(year)["errors"] += 1
        self.logger.error("%s", error_record)

    def _load_existing_data(self):
        """Loads existing JSON data so we don't overwrite when saving incrementally."""
        try:
            if os.path.isfile(self.json_file):
                with open(self.json_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        self.scraped_cases = data
                        for case in data:
                            case_id = case.get('case_id')
                            if case_id:
                                self.case_ids.add(str(case_id))
                            appeal_no = case.get('appeal_no', '')
                            if '/' in appeal_no:
                                c_no_str, yr_str = appeal_no.split('/', 1)
                                try:
                                    c_no = int(c_no_str)
                                    yr = int(yr_str)
                                    self.highest_cases[yr] = max(self.highest_cases.get(yr, 0), c_no)
                                except ValueError:
                                    pass
        except Exception as e:
            message = f"[!] Warning: Could not load existing JSON data: {e}"
            print(message)
            if hasattr(self, "logger"):
                self.logger.warning(message)

    @staticmethod
    def _parse_date(value):
        """Parse common SAT date strings into date objects."""
        if value is None:
            return None

        text = re.sub(r"\s+", " ", str(value).strip())
        if not text or text.upper() in {"NA", "N/A", "NIL", "-", "--"}:
            return None

        text = text.replace(",", "")
        text = re.sub(r"\bSept\b", "Sep", text, flags=re.IGNORECASE)

        for date_format in (
            "%d %b %Y",
            "%d %B %Y",
            "%d-%m-%Y",
            "%d/%m/%Y",
            "%d.%m.%Y",
            "%Y-%m-%d",
        ):
            try:
                return datetime.strptime(text, date_format).date()
            except ValueError:
                continue

        return None

    @classmethod
    def _normalize_date(cls, value):
        parsed_date = cls._parse_date(value)
        if parsed_date:
            return parsed_date.strftime("%d-%m-%Y")
        return str(value).strip() if value else ""

    @staticmethod
    def _is_disposed_status(status):
        normalized_status = str(status or "").strip().lower()
        return normalized_status in {"dispose", "disposed", "decided"} or "disposed" in normalized_status or "decided" in normalized_status

    @classmethod
    def _listing_dates(cls, history_details):
        if not history_details:
            return []

        parsed_dates = []
        for row in history_details.get("listing_history", []):
            parsed_date = cls._parse_date(row.get("date"))
            if parsed_date:
                parsed_dates.append(parsed_date)
        return parsed_dates

    @classmethod
    def _latest_listing_date(cls, history_details):
        parsed_dates = cls._listing_dates(history_details)
        if not parsed_dates:
            return ""
        return max(parsed_dates).strftime("%d-%m-%Y")

    @classmethod
    def _listing_date_count(cls, history_details):
        return len(cls._listing_dates(history_details))

    @staticmethod
    def _appeal_year(appeal_no):
        appeal_text = str(appeal_no or "").strip()
        if "/" not in appeal_text:
            return "unknown"

        year_text = appeal_text.rsplit("/", 1)[-1].strip()
        return year_text if year_text.isdigit() else "unknown"

    def _year_csv_file(self, case_record):
        year = self._appeal_year(case_record.get("appeal_no"))
        return os.path.join(self.output_dir, f"sat_cases_{year}.csv")

    def _append_csv_row(self, csv_file, case_record):
        file_exists = os.path.isfile(csv_file)
        with open(csv_file, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=self.csv_columns)
            if not file_exists:
                writer.writeheader()
            writer.writerow(case_record)

    def save_case(self, case_record):
        """Saves a single case record to CSV (append) and JSON (full rewrite) thread-safely."""
        with self.file_lock:
            if self.limit is not None and self.saved_this_run >= self.limit:
                self.global_stop_event.set()
                return False

            # Append to memory list and write JSON
            self.scraped_cases.append(case_record)
            if case_record.get("case_id"):
                self.case_ids.add(str(case_record["case_id"]))
            self.saved_this_run += 1
            with open(self.json_file, 'w', encoding='utf-8') as f:
                json.dump(self.scraped_cases, f, indent=4, ensure_ascii=False)
                
            # Append to combined and year-specific CSV exports.
            self._append_csv_row(self.csv_file, case_record)
            self._append_csv_row(self._year_csv_file(case_record), case_record)
            self._record_saved(case_record.get("appeal_no"))

            if self.limit is not None and self.saved_this_run >= self.limit:
                self.global_stop_event.set()

            return True

    def _case_record_from_row(self, session, token, year, appeal_type, case_no, row):
        tds = row.find_all('td')
        if len(tds) < 7:
            self._record_error(year, case_no, f"Result row had only {len(tds)} cells; expected at least 7")
            return None, token

        appeal_no_str = tds[3].text.strip()
        parties_str = tds[4].text.strip()
        filing_date_str = tds[5].text.strip()
        status = tds[6].text.strip()

        view_link = row.find('a', class_='view-case-info')
        case_id = view_link.get('data-id') if view_link else None

        if not case_id:
            self._record_error(year, case_no, "Result row did not contain a case_id")
            return None, token

        petitioner = ""
        respondent = ""
        if " vs " in parties_str:
            petitioner, respondent = parties_str.split(" vs ", 1)
        elif " Vs " in parties_str:
            petitioner, respondent = parties_str.split(" Vs ", 1)
        else:
            petitioner = parties_str

        is_disposed = self._is_disposed_status(status)
        if self.disposed_only and not is_disposed:
            return None, token

        time.sleep(1)
        history_details, token = self.scrape_case_history(session, token, case_id)

        if history_details and history_details.get("parties"):
            petitioner = history_details["parties"].get("petitioners", petitioner)
            respondent = history_details["parties"].get("respondents", respondent)

        listing_date_count = self._listing_date_count(history_details)
        disposal_date = self._latest_listing_date(history_details) if is_disposed else ""

        return {
            "case_id": case_id,
            "appeal_no": appeal_no_str,
            "case_type": appeal_type["name"],
            "filing_date": self._normalize_date(filing_date_str),
            "disposal_date": disposal_date,
            "case_status": status,
            "listing_date_count": listing_date_count,
            "petitioners": petitioner.strip(),
            "respondents": respondent.strip(),
            "scraped_on": datetime.now().strftime("%d-%m-%Y")
        }, token

    def _bootstrap_session(self):
        """Initializes a new session and retrieves the first security token."""
        self._log("info", f"[*] Initializing new session for worker...")
        session = requests.Session()
        response = session.get(self.base_url, headers=self.headers)
        if response.status_code != 200:
            raise Exception(f"Failed to bootstrap session: HTTP {response.status_code}")
            
        soup = BeautifulSoup(response.text, 'html.parser')
        token_input = soup.find('input', {'id': 'security_token'})
        if not token_input:
            raise Exception("CSRF 'security_token' not found in bootstrap DOM!")
            
        return session, token_input.get('value')

    def scrape_case_history(self, session, token, case_id):
        """Fetches the detailed case history modal content and parses it."""
        payload = {
            "filing_no": case_id,
            "token": token
        }
        
        try:
            response = session.post(self.history_url, data=payload, headers=self.ajax_headers, timeout=15)
            if response.status_code != 200:
                return None, token
                
            res_json = response.json()
            new_token = res_json.get('token', token)
            
            html_content = res_json.get('content', '')
            soup = BeautifulSoup(html_content, 'html.parser')
            
            tables = soup.find_all('table')
            history_details = {
                "parties": {},
                "listing_history": []
            }
            
            for table in tables:
                headers = [th.text.strip() for th in table.find_all('th')]
                
                if "Applicant" in headers and "Respondent" in headers:
                    rows = table.find_all('tr')
                    if len(rows) > 1:
                        tds = rows[1].find_all('td')
                        if len(tds) == 2:
                            history_details["parties"] = {
                                "petitioners": tds[0].text.strip(),
                                "respondents": tds[1].text.strip()
                            }
                            
                elif "Listing Date" in headers and "Bench" in headers and "Presiding Officer" in headers:
                    rows_data = []
                    for row in table.find_all('tr')[1:]:
                        tds = row.find_all('td')
                        if len(tds) >= 4:
                            date = tds[0].text.strip()
                            bench = tds[1].text.strip()
                            officer = tds[2].text.strip()
                            
                            order_link = tds[3].find('a')
                            pdf_url = order_link.get('href') if (order_link and 'href' in order_link.attrs) else None
                            if pdf_url and pdf_url.startswith("#"):
                                pdf_url = None
                                
                            rows_data.append({
                                "date": date,
                                "bench": bench,
                                "presiding_officer": officer,
                                "order_pdf_url": pdf_url
                            })
                    history_details["listing_history"] = rows_data
                    
            return history_details, new_token
        except Exception as e:
            self._record_error(None, None, f"Error fetching history for ID {case_id}: {e}")
            self._log("warning", f"    [!] Error fetching history for ID {case_id}: {e}")
            return None, token

    def _scrape_case_worker(self, year, appeal_type, current_case, highest_found, lock, stop_event):
        try:
            session, token = self._bootstrap_session()
        except Exception as e:
            self._record_error(year, None, f"Worker failed to start session: {e}")
            self._log("error", f"[!] Worker failed to start session: {e}")
            return

        while not stop_event.is_set() and not self.global_stop_event.is_set():
            with lock:
                if stop_event.is_set() or self.global_stop_event.is_set():
                    break
                case_no = current_case[0]
                if case_no - highest_found[0] > self.missing_case_gap:
                    self._record_stop(year, f"Stopped after checking more than {self.missing_case_gap} case numbers beyond highest found case {highest_found[0]}.")
                    stop_event.set()
                    break
                current_case[0] += 1
                
            self._record_search(year, case_no)
            self._log("info", f"  * Searching {appeal_type['name']} Case No. {case_no} / {year}...")
            
            payload = {
                "bench": self.bench,
                "case_type": appeal_type["id"],
                "case_no": str(case_no),
                "filing_year": str(year),
                "token": token
            }
            
            try:
                response = session.post(self.search_url, data=payload, headers=self.ajax_headers, timeout=12)
                if response.status_code != 200:
                    self._record_error(year, case_no, f"Search request failed with HTTP {response.status_code}")
                    self._log("warning", f"    [!] Search request failed (HTTP {response.status_code}). Retrying...")
                    time.sleep(2)
                    continue
                    
                res_json = response.json()
                token = res_json.get('token', token)
                
                content_html = res_json.get('content', '')
                soup = BeautifulSoup(content_html, 'html.parser')
                
                if "No records found" in content_html or not soup.find('tr'):
                    time.sleep(0.5)
                    continue
                    
                rows = soup.find_all('tr')
                if len(rows) > 1:
                    tds = rows[1].find_all('td')
                    if len(tds) < 7:
                        self._record_error(year, case_no, f"Result row had only {len(tds)} cells; expected at least 7")
                        continue

                    appeal_no_str = tds[3].text.strip()
                    parties_str = tds[4].text.strip()
                    filing_date_str = tds[5].text.strip()
                    status = tds[6].text.strip()
                    
                    view_link = rows[1].find('a', class_='view-case-info')
                    case_id = view_link.get('data-id') if view_link else None
                    
                    if not case_id:
                        self._record_error(year, case_no, "Result row did not contain a case_id")
                        continue
                        
                    self._record_found(year, case_no, appeal_no_str)
                    self._log("info", f"    [+] Found Case: {appeal_no_str} | ID: {case_id}")
                    
                    with lock:
                        highest_found[0] = max(highest_found[0], case_no)
                        
                    petitioner = ""
                    respondent = ""
                    if " vs " in parties_str:
                        petitioner, respondent = parties_str.split(" vs ", 1)
                    elif " Vs " in parties_str:
                        petitioner, respondent = parties_str.split(" Vs ", 1)
                    else:
                        petitioner = parties_str

                    is_disposed = self._is_disposed_status(status)
                    if self.disposed_only and not is_disposed:
                        continue

                    time.sleep(1)
                    history_details, token = self.scrape_case_history(session, token, case_id)
                    
                    if history_details and history_details.get("parties"):
                        petitioner = history_details["parties"].get("petitioners", petitioner)
                        respondent = history_details["parties"].get("respondents", respondent)

                    listing_date_count = self._listing_date_count(history_details)
                    disposal_date = self._latest_listing_date(history_details) if is_disposed else ""
                    
                    case_record = {
                        "case_id": case_id,
                        "appeal_no": appeal_no_str,
                        "case_type": appeal_type["name"],
                        "filing_date": self._normalize_date(filing_date_str),
                        "disposal_date": disposal_date,
                        "case_status": status,
                        "listing_date_count": listing_date_count,
                        "petitioners": petitioner.strip(),
                        "respondents": respondent.strip(),
                        "scraped_on": datetime.now().strftime("%d-%m-%Y")
                    }
                    
                    if self.save_case(case_record):
                        self._log("info", f"    [✓] Saved {appeal_no_str} incrementally. Total in memory: {len(self.scraped_cases)}")
                    
            except Exception as e:
                self._record_error(year, case_no, f"Error during search loop: {e}")
                self._log("error", f"    [!] Error during search loop for {year} case {case_no}: {e}")
                time.sleep(2)
                
            time.sleep(self.request_delay) 

    def scrape_year(self, year, appeal_type, workers_per_year=5):
        """Worker function to scrape all cases for a specific year and appeal type concurrently."""
        self._log("info", f"[*] Starting concurrent scraping for {year} {appeal_type['name']} with {workers_per_year} threads...")
        
        start_case_no = self.highest_cases.get(int(year), 0) + 1
        if start_case_no > 1:
            self._log("info", f"  -> Resuming {year} from Case No. {start_case_no} (Skipping already scraped cases)")
            
        highest_found = [start_case_no - 1]
        current_case = [start_case_no]
        lock = threading.Lock()
        stop_event = threading.Event()
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers_per_year) as executor:
            futures = [executor.submit(self._scrape_case_worker, year, appeal_type, current_case, highest_found, lock, stop_event) for _ in range(workers_per_year)]
            concurrent.futures.wait(futures)
            
        self._log("info", f"[-] Finished year {year} {appeal_type['name']}.")

    def _fill_missing_year(self, year, appeal_type, scan_from, scan_to):
        expected_count = self.expected_counts.get(str(year))
        year_csv_file = os.path.join(self.output_dir, f"sat_cases_{year}.csv")
        current_count = self._count_csv_rows(year_csv_file)

        if expected_count is not None and current_count >= expected_count:
            self._record_stop(year, f"Skipped fill-missing because actual count {current_count} already meets expected count {expected_count}.")
            self._log("info", f"[-] Skipping {year}; actual count {current_count} already meets expected count {expected_count}.")
            return

        try:
            session, token = self._bootstrap_session()
        except Exception as e:
            self._record_error(year, None, f"Fill-missing worker failed to start session: {e}")
            self._log("error", f"[!] Fill-missing worker failed to start session for {year}: {e}")
            return

        self._log("info", f"[*] Filling missing {appeal_type['name']} cases for {year}; scanning case numbers {scan_from}-{scan_to}.")

        for case_no in range(scan_from, scan_to + 1):
            if self.global_stop_event.is_set():
                break

            current_count = self._count_csv_rows(year_csv_file)
            if expected_count is not None and current_count >= expected_count:
                self._record_stop(year, f"Stopped fill-missing because actual count reached expected count {expected_count}.")
                break

            self._record_search(year, case_no)
            self._log("info", f"  * Fill-checking {appeal_type['name']} Case No. {case_no} / {year}...")

            payload = {
                "bench": self.bench,
                "case_type": appeal_type["id"],
                "case_no": str(case_no),
                "filing_year": str(year),
                "token": token
            }

            try:
                response = session.post(self.search_url, data=payload, headers=self.ajax_headers, timeout=12)
                if response.status_code != 200:
                    self._record_error(year, case_no, f"Fill-missing search failed with HTTP {response.status_code}")
                    self._log("warning", f"    [!] Fill-missing search failed (HTTP {response.status_code}).")
                    time.sleep(2)
                    continue

                res_json = response.json()
                token = res_json.get('token', token)
                content_html = res_json.get('content', '')
                soup = BeautifulSoup(content_html, 'html.parser')

                if "No records found" in content_html or not soup.find('tr'):
                    time.sleep(self.request_delay)
                    continue

                rows = soup.find_all('tr')
                for row in rows[1:]:
                    view_link = row.find('a', class_='view-case-info')
                    case_id = view_link.get('data-id') if view_link else None
                    if not case_id:
                        self._record_error(year, case_no, "Result row did not contain a case_id")
                        continue

                    with self.case_id_lock:
                        if str(case_id) in self.case_ids:
                            continue

                    record, token = self._case_record_from_row(session, token, year, appeal_type, case_no, row)
                    if not record:
                        continue

                    case_id = str(record.get("case_id", ""))
                    with self.case_id_lock:
                        if case_id in self.case_ids:
                            continue
                        self.case_ids.add(case_id)

                    self._record_found(year, case_no, record["appeal_no"])
                    if self.save_case(record):
                        self._log("info", f"    [+] Added missing case {record['appeal_no']} | ID: {case_id}.")

            except Exception as e:
                self._record_error(year, case_no, f"Fill-missing error during search loop: {e}")
                self._log("error", f"    [!] Fill-missing error for {year} case {case_no}: {e}")
                time.sleep(2)

            time.sleep(self.request_delay)

        self._log("info", f"[-] Finished fill-missing for {year} {appeal_type['name']}.")

    def fill_missing_cases(self, start_year=2022, end_year=2025, appeal_types=None, scan_multiplier=4, min_case_by_year=None, max_case_by_year=None):
        if appeal_types is None:
            appeal_types = [{"id": "1", "name": "SEBI"}]

        min_case_by_year = min_case_by_year or {}
        max_case_by_year = max_case_by_year or {}
        tasks = []
        for year in range(start_year, end_year + 1):
            year_key = str(year)
            expected_count = self.expected_counts.get(year_key, 0)
            existing_highest = self.highest_cases.get(year, 0)
            default_scan_to = max(existing_highest, expected_count * max(1, scan_multiplier))
            scan_from = int(min_case_by_year.get(year_key, 1))
            scan_to = int(max_case_by_year.get(year_key, default_scan_to))
            for appeal_type in appeal_types:
                tasks.append((year, appeal_type, scan_from, scan_to))

        self._log("info", f"\n[*] Starting fill-missing scan for {len(tasks)} tasks.")
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.max_workers, len(tasks) or 1)) as executor:
            futures = [executor.submit(self._fill_missing_year, year, appeal_type, scan_from, scan_to) for year, appeal_type, scan_from, scan_to in tasks]
            concurrent.futures.wait(futures)

        self._log("info", "\n[✓] Fill-missing scan has finished executing.")
        self.write_audit_report()

    def run_scraper(self, start_year=2022, end_year=2025, appeal_types=None):
        """Runs the scraper using multiple threads."""
        if appeal_types is None:
            appeal_types = [{"id": "1", "name": "SEBI"}]
        
        tasks = []
        for year in range(start_year, end_year + 1):
            for appeal_type in appeal_types:
                tasks.append((year, appeal_type))
                
        case_type_names = ", ".join(sorted({task[1]["name"] for task in tasks}))
        self._log("info", f"\n[*] Starting parallel scraper for {len(tasks)} tasks (Years {start_year}-{end_year}, {case_type_names}) with {self.max_workers} overall workers.")
        
        # Determine how many workers each year can get, based on the global max_workers
        workers_per_year = max(1, self.max_workers // max(1, len(tasks)))
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as executor:
            futures = [executor.submit(self.scrape_year, year, appeal_type, workers_per_year) for year, appeal_type in tasks]
            concurrent.futures.wait(futures)
            
        self._log("info", "\n[✓] All worker threads have finished executing.")
        self.write_audit_report()

    @staticmethod
    def _count_csv_rows(csv_file):
        if not os.path.isfile(csv_file):
            return 0

        with open(csv_file, newline='', encoding='utf-8') as f:
            return sum(1 for _ in csv.DictReader(f))

    def _audit_years_from_files(self):
        years = set(str(year) for year in self.expected_counts)
        for file_name in os.listdir(self.output_dir):
            match = re.fullmatch(r"sat_cases_(\d{4})\.csv", file_name)
            if match:
                years.add(match.group(1))
        return sorted(years)

    def _year_file_appeal_bounds(self, csv_file):
        if not os.path.isfile(csv_file):
            return "", ""

        appeal_numbers = []
        with open(csv_file, newline='', encoding='utf-8') as f:
            for row in csv.DictReader(f):
                appeal_no = row.get("appeal_no", "")
                if "/" not in appeal_no:
                    continue
                case_no_text, year_text = appeal_no.rsplit("/", 1)
                try:
                    appeal_numbers.append((int(case_no_text), int(year_text), appeal_no))
                except ValueError:
                    continue

        if not appeal_numbers:
            return "", ""

        appeal_numbers.sort()
        return appeal_numbers[0][2], appeal_numbers[-1][2]

    def _build_audit_rows(self):
        rows = []
        for year in self._audit_years_from_files():
            csv_file = os.path.join(self.output_dir, f"sat_cases_{year}.csv")
            actual_count = self._count_csv_rows(csv_file)
            expected_count = self.expected_counts.get(year)
            run_stats = self.audit["years"].get(year, {})
            first_appeal_no, last_appeal_no = self._year_file_appeal_bounds(csv_file)

            if expected_count is None:
                difference = ""
                status = "NO_EXPECTED_COUNT"
            else:
                difference = actual_count - expected_count
                if difference == 0:
                    status = "OK"
                elif difference < 0:
                    status = "SHORTFALL"
                else:
                    status = "SURPLUS"

            rows.append({
                "year": year,
                "actual_count": actual_count,
                "expected_count": expected_count if expected_count is not None else "",
                "difference": difference,
                "status": status,
                "searched_this_run": run_stats.get("searched", 0),
                "found_this_run": run_stats.get("found", 0),
                "saved_this_run": run_stats.get("saved", 0),
                "highest_found_case_no": run_stats.get("highest_found_case_no", ""),
                "last_checked_case_no": run_stats.get("last_checked_case_no", ""),
                "first_appeal_no": first_appeal_no,
                "last_appeal_no": last_appeal_no,
                "stop_reason": run_stats.get("stop_reason", ""),
                "errors": run_stats.get("errors", 0),
            })
        return rows

    def write_audit_report(self):
        self.audit["completed_at"] = datetime.now().isoformat(timespec="seconds")
        rows = self._build_audit_rows()

        fieldnames = [
            "year",
            "actual_count",
            "expected_count",
            "difference",
            "status",
            "searched_this_run",
            "found_this_run",
            "saved_this_run",
            "highest_found_case_no",
            "last_checked_case_no",
            "first_appeal_no",
            "last_appeal_no",
            "stop_reason",
            "errors",
        ]
        with open(self.audit_csv_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        audit_payload = {
            **self.audit,
            "audit_rows": rows,
            "combined_csv_count": self._count_csv_rows(self.csv_file),
            "log_file": self.log_file,
        }
        with open(self.audit_json_file, 'w', encoding='utf-8') as f:
            json.dump(audit_payload, f, indent=4, ensure_ascii=False)

        with open(self.audit_md_file, 'w', encoding='utf-8') as f:
            f.write("# SAT Scraper Audit Report\n\n")
            f.write(f"- Started: {self.audit['started_at']}\n")
            f.write(f"- Completed: {self.audit['completed_at']}\n")
            f.write(f"- Output directory: `{self.output_dir}`\n")
            f.write(f"- Combined CSV rows: {audit_payload['combined_csv_count']}\n")
            f.write(f"- Error count: {len(self.audit['errors'])}\n")
            f.write(f"- Log file: `{self.log_file}`\n\n")
            f.write("| Year | Actual | Expected | Difference | Status | First Appeal | Last Appeal |\n")
            f.write("|---|---:|---:|---:|---|---|---|\n")
            for row in rows:
                f.write(
                    f"| {row['year']} | {row['actual_count']} | {row['expected_count']} | "
                    f"{row['difference']} | {row['status']} | {row['first_appeal_no']} | {row['last_appeal_no']} |\n"
                )
            if self.audit["errors"]:
                f.write("\n## Errors\n\n")
                for error in self.audit["errors"]:
                    f.write(f"- Year {error['year']} case {error['case_no']}: {error['message']}\n")

        self._log("info", f"[*] Wrote audit reports: {self.audit_csv_file}, {self.audit_json_file}, {self.audit_md_file}")


def parse_expected_counts(value):
    if value is None:
        return DEFAULT_EXPECTED_COUNTS.copy()

    if not value.strip():
        return {}

    expected_counts = {}
    for item in value.split(","):
        if "=" not in item:
            raise argparse.ArgumentTypeError("Expected counts must look like 2022=992,2023=726")
        year, count = item.split("=", 1)
        year = year.strip()
        count = count.strip()
        if not year.isdigit() or not count.isdigit():
            raise argparse.ArgumentTypeError("Expected count years and values must be numeric")
        expected_counts[year] = int(count)
    return expected_counts


def parse_year_int_map(value):
    if not value:
        return {}

    parsed = {}
    for item in value.split(","):
        if "=" not in item:
            raise argparse.ArgumentTypeError("Expected format is 2022=2500,2023=2000")
        year, number = item.split("=", 1)
        year = year.strip()
        number = number.strip()
        if not year.isdigit() or not number.isdigit():
            raise argparse.ArgumentTypeError("Years and values must be numeric")
        parsed[year] = int(number)
    return parsed

def parse_args():
    parser = argparse.ArgumentParser(description="Scrape SAT case-status metadata.")
    parser.add_argument("--output", default="exports", help="Relative output directory. Default: exports")
    parser.add_argument("--start-year", type=int, default=2022, help="First filing year to scrape.")
    parser.add_argument("--end-year", type=int, default=2025, help="Last filing year to scrape.")
    parser.add_argument("--workers", type=int, default=8, help="Overall worker count. Default: 8")
    parser.add_argument("--bench", default="1", help="SAT bench id. Default: 1")
    parser.add_argument("--case-type-id", default="1", help="SAT case type id. Default: 1")
    parser.add_argument("--case-type-name", default="SEBI", help="Case type label. Default: SEBI")
    parser.add_argument("--request-delay", type=float, default=1.0, help="Delay after each search request in seconds.")
    parser.add_argument("--missing-case-gap", type=int, default=100, help="Stop a year after this many case numbers beyond the latest found case.")
    parser.add_argument("--limit", type=int, help="Stop after saving this many records in the current run.")
    parser.add_argument("--disposed-only", action="store_true", help="Save only disposed/decided cases.")
    parser.add_argument("--expected-counts", type=parse_expected_counts, default=DEFAULT_EXPECTED_COUNTS.copy(), help="Comma-separated expected counts, e.g. 2022=992,2023=726. Use an empty string to disable expected-count checks.")
    parser.add_argument("--audit-only", action="store_true", help="Write audit reports for existing exports without scraping.")
    parser.add_argument("--fill-missing", action="store_true", help="Rescan earlier case numbers and append only case IDs not already present in the exports.")
    parser.add_argument("--missing-scan-multiplier", type=int, default=4, help="Fill-missing scans up to expected_count multiplied by this value unless --max-case-by-year overrides it.")
    parser.add_argument("--min-case-by-year", type=parse_year_int_map, default={}, help="Optional fill-missing scan starting points, e.g. 2022=1800,2023=500.")
    parser.add_argument("--max-case-by-year", type=parse_year_int_map, default={}, help="Optional fill-missing scan ceilings, e.g. 2022=3000,2023=2500.")
    return parser.parse_args()

if __name__ == "__main__":
    args = parse_args()
    scraper = SATScraper(
        output_dir=args.output,
        max_workers=args.workers,
        bench=args.bench,
        request_delay=args.request_delay,
        missing_case_gap=args.missing_case_gap,
        disposed_only=args.disposed_only,
        limit=args.limit,
        expected_counts=args.expected_counts,
    )
    if args.audit_only:
        scraper.write_audit_report()
        raise SystemExit(0)

    if args.fill_missing:
        scraper.fill_missing_cases(
            start_year=args.start_year,
            end_year=args.end_year,
            appeal_types=[{"id": args.case_type_id, "name": args.case_type_name}],
            scan_multiplier=args.missing_scan_multiplier,
            min_case_by_year=args.min_case_by_year,
            max_case_by_year=args.max_case_by_year,
        )
        raise SystemExit(0)

    scraper.run_scraper(
        start_year=args.start_year,
        end_year=args.end_year,
        appeal_types=[{"id": args.case_type_id, "name": args.case_type_name}],
    )
