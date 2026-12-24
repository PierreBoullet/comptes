#!/usr/bin/env python3
"""Local dashboard server that exposes CSV files from the data directory."""

from __future__ import annotations

import json
import csv
import hashlib
import re
import shutil
import sqlite3
import unicodedata
from collections import Counter
from datetime import date
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
IMPORTED_DIR = ROOT / "imported_files"
DATABASE_PATH = ROOT / "reference.sqlite3"


HEADER_ALIASES = {
    "date": ("date", "date operation", "date d operation", "date comptable"),
    "label": ("libelle", "operation", "description", "intitule", "designation"),
    "amount": ("montant", "amount", "valeur"),
    "debit": ("debit", "retrait", "depense"),
    "credit": ("credit", "versement", "recette"),
    "category": ("categorie", "category"),
    "source": ("source", "fichier"),
}


def normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.strip().lower())
    ascii_value = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", ascii_value).strip()


def find_header(headers: list[str], logical_name: str) -> str | None:
    normalized_headers = {normalize(header): header for header in headers}
    for alias in HEADER_ALIASES[logical_name]:
        header = normalized_headers.get(normalize(alias))
        if header:
            return header
    return None


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]], csv.Dialect]:
    for encoding in ("utf-8-sig", "cp1252", "iso-8859-1"):
        try:
            content = path.read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError(f"Unable to decode {path.name}")

    dialect = csv.Sniffer().sniff(content[:4096], delimiters=";,\t,")
    reader = csv.DictReader(content.splitlines(), dialect=dialect)
    if not reader.fieldnames:
        raise ValueError(f"{path.name} has no header row")
    return reader.fieldnames, list(reader), dialect


def parse_amount(value: str) -> float:
    cleaned = str(value or "").replace("\u00a0", " ").replace(" ", "")
    cleaned = cleaned.replace("EUR", "").replace("€", "").replace(",", ".")
    cleaned = re.sub(r"[^0-9.+-]", "", cleaned)
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_date(value: str) -> str | None:
    text = str(value or "").strip()
    for pattern, date_format in ((r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", "%d/%m/%Y"),
                                (r"^(\d{1,2})\.(\d{1,2})\.(\d{2,4})$", "%d.%m.%Y"),
                                (r"^(\d{4})-(\d{1,2})-(\d{1,2})$", "%Y-%m-%d")):
        if re.match(pattern, text):
            from datetime import datetime
            parsed = datetime.strptime(text, date_format.replace("%Y", "%Y"))
            return parsed.strftime("%Y-%m-%d")
    return text or None


def valid_month(value: str) -> bool:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        return False
    return True


def consecutive_month_count(months: list[str]) -> int:
    longest = current = 0
    previous = None
    for month in sorted(set(months)):
        year, month_number = (int(part) for part in month.split("-"))
        ordinal = year * 12 + month_number
        current = current + 1 if previous is not None and ordinal == previous + 1 else 1
        longest = max(longest, current)
        previous = ordinal
    return longest


def transaction_month_condition() -> str:
    return "COALESCE(NULLIF(assignment_month, ''), substr(date, 1, 7)) = ?"


def recurring_label_matches(left: str, right: str) -> bool:
    normalized_left = normalize(left)
    normalized_right = normalize(right)
    return bool(normalized_left and normalized_right) and (
        normalized_left == normalized_right
        or normalized_left in normalized_right
        or normalized_right in normalized_left
    )


def closest_amount_match(rows: list[sqlite3.Row], amount: float) -> sqlite3.Row | None:
    if not rows:
        return None
    expected_cents = round(amount * 100)
    ranked = sorted(
        [
            (abs(round(float(row["amount"]) * 100) - expected_cents), row)
            for row in rows
        ],
        key=lambda match: match[0],
    )
    if ranked[0][0] <= 1 or len(ranked) == 1:
        return ranked[0][1]
    tolerance = max(200, round(abs(expected_cents) * 0.25))
    if ranked[0][0] <= tolerance and ranked[0][0] < ranked[1][0]:
        return ranked[0][1]
    return None


def detect_recurring_operations(connection: sqlite3.Connection) -> list[dict[str, object]]:
    bank_days_by_operation = {}
    for row in connection.execute("""
        SELECT label, category, type,
               GROUP_CONCAT(CAST(substr(date, 9, 2) AS INTEGER)) AS bank_days
        FROM transactions
        WHERE source_file LIKE 'RELEVE_%'
          AND date GLOB '????-??-??'
          AND COALESCE(is_planned, 0) = 0
        GROUP BY label, category, type
    """):
        days = [int(day) for day in row["bank_days"].split(",")]
        frequencies = Counter(days)
        most_frequent = max(frequencies.values())
        usual_days = sorted(day for day, frequency in frequencies.items() if frequency == most_frequent)
        if most_frequent == 1 and len(days) > 2:
            ordered_days = sorted(days)
            middle = len(ordered_days) // 2
            median_day = ordered_days[middle] if len(ordered_days) % 2 else (ordered_days[middle - 1] + ordered_days[middle]) / 2
            usual_days = [int(median_day + 0.5)]
        bank_days_by_operation[(row["label"], row["category"], row["type"])] = usual_days

    rows = connection.execute("""
        SELECT label, category, type, amount_cents, COUNT(DISTINCT month) AS months_seen,
               GROUP_CONCAT(DISTINCT month) AS months, MAX(month) AS last_seen
        FROM (
            SELECT label, category, type, CAST(ROUND(amount * 100) AS INTEGER) AS amount_cents,
                   COALESCE(NULLIF(assignment_month, ''), substr(date, 1, 7)) AS month
            FROM transactions
            WHERE date IS NOT NULL AND COALESCE(is_planned, 0) = 0 AND amount != 0
        )
        WHERE month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'
        GROUP BY label, category, type, amount_cents
        HAVING COUNT(DISTINCT month) >= 3
    """).fetchall()
    operations: list[dict[str, object]] = []
    for row in rows:
        months = row["months"].split(",")
        consecutive_months = consecutive_month_count(months)
        if consecutive_months < 3:
            continue
        amount_cents = int(row["amount_cents"])
        key_source = "|".join((
            normalize(row["label"]),
            normalize(row["category"]),
            row["type"],
            str(amount_cents),
        ))
        operation = {
            "key": hashlib.sha256(key_source.encode("utf-8")).hexdigest(),
            "label": row["label"],
            "category": row["category"],
            "type": row["type"],
            "amount": amount_cents / 100,
            "months_seen": int(row["months_seen"]),
            "consecutive_months": consecutive_months,
            "last_seen": row["last_seen"],
            "usual_days": bank_days_by_operation.get((row["label"], row["category"], row["type"]), []),
        }
        connection.execute("""
            INSERT INTO recurring_operations(key, label, category, type, amount, months_seen, consecutive_months, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                label = excluded.label,
                category = excluded.category,
                type = excluded.type,
                amount = excluded.amount,
                months_seen = excluded.months_seen,
                consecutive_months = excluded.consecutive_months,
                last_seen = excluded.last_seen
        """, (
            operation["key"], operation["label"], operation["category"], operation["type"],
            operation["amount"], operation["months_seen"], operation["consecutive_months"], operation["last_seen"],
        ))
        operations.append(operation)
    suppressed_keys = {
        row["operation_key"]
        for row in connection.execute("SELECT operation_key FROM recurring_operation_suppressions")
    }
    return sorted(
        (operation for operation in operations if operation["key"] not in suppressed_keys),
        key=lambda operation: (str(operation["type"]), str(operation["label"]).casefold(), float(operation["amount"])),
    )


def find_real_occurrence(
    connection: sqlite3.Connection,
    operation: dict[str, object],
    month: str,
) -> sqlite3.Row | None:
    rows = connection.execute(f"""
        SELECT id, label, amount
        FROM transactions
        WHERE {transaction_month_condition()}
          AND type = ? AND is_planned = 0
          AND id NOT IN (
              SELECT transaction_id FROM recurring_occurrences
              WHERE month = ? AND completed = 1 AND transaction_id IS NOT NULL AND operation_key != ?
          )
    """, (month, operation["type"], month, operation["key"])).fetchall()
    label_matches = [
        row for row in rows
        if recurring_label_matches(str(operation["label"]), row["label"])
    ]
    return closest_amount_match(label_matches, float(operation["amount"]))


def find_planned_transaction(
    connection: sqlite3.Connection,
    label: str,
    amount: float,
    transaction_type: str,
    month: str,
) -> sqlite3.Row | None:
    rows = connection.execute(f"""
        SELECT id, label, amount
        FROM transactions
        WHERE {transaction_month_condition()}
          AND type = ? AND is_planned = 1
    """, (month, transaction_type)).fetchall()
    matches = [row for row in rows if recurring_label_matches(label, row["label"])]
    return closest_amount_match(matches, amount)


def planning_payload(connection: sqlite3.Connection, month: str) -> dict[str, object]:
    operations = detect_recurring_operations(connection)
    results = []
    for operation in operations:
        occurrence = connection.execute(
            "SELECT completed, transaction_id FROM recurring_occurrences WHERE operation_key = ? AND month = ?",
            (operation["key"], month),
        ).fetchone()
        if occurrence is None:
            actual = find_real_occurrence(connection, operation, month)
            completed = actual is not None
            transaction_id = actual["id"] if actual else None
            connection.execute(
                "INSERT INTO recurring_occurrences(operation_key, month, completed, transaction_id) VALUES (?, ?, ?, ?)",
                (operation["key"], month, int(completed), transaction_id),
            )
        else:
            completed = bool(occurrence["completed"])
            transaction_id = occurrence["transaction_id"]
            if not completed:
                actual = find_real_occurrence(connection, operation, month)
                if actual:
                    completed = True
                    transaction_id = actual["id"]
                    connection.execute(
                        "UPDATE recurring_occurrences SET completed = 1, transaction_id = ? WHERE operation_key = ? AND month = ?",
                        (transaction_id, operation["key"], month),
                    )
        results.append({
            **operation,
            "completed": completed,
            "transaction_id": transaction_id,
            "can_undo": bool(
                completed
                and transaction_id
                and (transaction := connection.execute(
                    "SELECT is_planned FROM transactions WHERE id = ?",
                    (transaction_id,),
                ).fetchone())
                and transaction["is_planned"]
            ),
        })

    connection.commit()
    pending_operations = [operation for operation in results if not operation["completed"]]
    completed_operations = [operation for operation in results if operation["completed"]]
    return {
        "month": month,
        "operations": pending_operations,
        "completed_operations": completed_operations,
        "summary": {
            "count": len(results),
            "completed": sum(1 for operation in results if operation["completed"]),
            "income": round(sum(float(operation["amount"]) for operation in results if float(operation["amount"]) > 0), 2),
            "expenses": round(sum(abs(float(operation["amount"])) for operation in results if float(operation["amount"]) < 0), 2),
        },
    }


def initialize_database() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT NOT NULL,
            source_row INTEGER NOT NULL,
            date TEXT,
            label TEXT NOT NULL,
            amount REAL NOT NULL,
            category TEXT NOT NULL,
            type TEXT NOT NULL,
            source TEXT,
            UNIQUE(source_file, source_row)
        )
    """)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(transactions)")}
    if "assignment_month" not in columns:
        connection.execute("ALTER TABLE transactions ADD COLUMN assignment_month TEXT")
    if "is_planned" not in columns:
        connection.execute("ALTER TABLE transactions ADD COLUMN is_planned INTEGER NOT NULL DEFAULT 0")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS imports (
            source_file TEXT PRIMARY KEY,
            imported_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            name TEXT PRIMARY KEY COLLATE NOCASE,
            type TEXT NOT NULL CHECK(type IN ('Recettes', 'Dépenses'))
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS category_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            matches TEXT NOT NULL,
            category TEXT NOT NULL,
            type TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS recurring_operations (
            key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            category TEXT NOT NULL,
            type TEXT NOT NULL,
            amount REAL NOT NULL,
            months_seen INTEGER NOT NULL,
            consecutive_months INTEGER NOT NULL,
            last_seen TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS recurring_occurrences (
            operation_key TEXT NOT NULL,
            month TEXT NOT NULL,
            completed INTEGER NOT NULL CHECK(completed IN (0, 1)),
            transaction_id INTEGER,
            PRIMARY KEY(operation_key, month)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS recurring_operation_suppressions (
            operation_key TEXT PRIMARY KEY,
            suppressed_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    migrate_categories(connection)
    remove_duplicate_bank_transactions(connection)
    connection.commit()
    return connection


def migrate_categories(connection: sqlite3.Connection) -> None:
    has_categories = connection.execute("SELECT 1 FROM categories LIMIT 1").fetchone()
    if not has_categories:
        rules_path = ROOT / "categories.json"
        rules = json.loads(rules_path.read_text(encoding="utf-8")) if rules_path.exists() else []
        for rule in rules:
            category = str(rule.get("category", "")).strip()
            if not category:
                continue
            category_type = rule.get("type") if rule.get("type") in ("Recettes", "Dépenses") else "Dépenses"
            connection.execute("INSERT OR IGNORE INTO categories(name, type) VALUES (?, ?)", (category, category_type))
            matches = rule.get("match", [])
            if isinstance(matches, list) and matches:
                connection.execute(
                    "INSERT INTO category_rules(matches, category, type) VALUES (?, ?, ?)",
                    (json.dumps(matches, ensure_ascii=False), category, category_type),
                )
        connection.execute("INSERT OR IGNORE INTO categories(name, type) VALUES (?, ?)", ("Divers", "Dépenses"))

    transactions = connection.execute("SELECT DISTINCT category, type FROM transactions").fetchall()
    for row in transactions:
        category = str(row["category"] or "").strip()
        if not category:
            continue
        category_type = row["type"] if row["type"] in ("Recettes", "Dépenses") else "Dépenses"
        connection.execute("INSERT OR IGNORE INTO categories(name, type) VALUES (?, ?)", (category, category_type))


def categories_payload(connection: sqlite3.Connection) -> dict[str, object]:
    migrate_categories(connection)
    categories = [
        dict(row)
        for row in connection.execute("SELECT name, type FROM categories ORDER BY type, name COLLATE NOCASE")
    ]
    rules = [
        {
            "match": json.loads(row["matches"]),
            "category": row["category"],
            "type": row["type"],
        }
        for row in connection.execute("SELECT matches, category, type FROM category_rules ORDER BY id")
    ]
    return {"categories": categories, "rules": rules}


def is_bank_statement(source_file: str) -> bool:
    return source_file.upper().startswith("RELEVE_")


def transaction_fingerprint(date: str | None, label: str, amount: float, transaction_type: str) -> tuple[str | None, str, int, str]:
    return date, normalize(label), round(amount * 100), transaction_type


def remove_duplicate_bank_transactions(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        "SELECT id, source_file, date, label, amount, type FROM transactions "
        "WHERE source_file LIKE 'RELEVE_%' ORDER BY id"
    ).fetchall()
    seen: set[tuple[str | None, str, int, str]] = set()
    duplicate_ids: list[int] = []
    for row in rows:
        fingerprint = transaction_fingerprint(row["date"], row["label"], row["amount"], row["type"])
        if fingerprint in seen:
            duplicate_ids.append(row["id"])
        else:
            seen.add(fingerprint)
    if duplicate_ids:
        connection.executemany("DELETE FROM transactions WHERE id = ?", ((transaction_id,) for transaction_id in duplicate_ids))


def import_pending_files(connection: sqlite3.Connection) -> int:
    DATA_DIR.mkdir(exist_ok=True)
    IMPORTED_DIR.mkdir(exist_ok=True)
    imported_count = 0
    rules = [
        {
            "match": json.loads(row["matches"]),
            "category": row["category"],
            "type": row["type"],
        }
        for row in connection.execute("SELECT matches, category, type FROM category_rules ORDER BY id")
    ]

    for path in sorted(DATA_DIR.glob("*.csv")):
        if connection.execute("SELECT 1 FROM imports WHERE source_file = ?", (path.name,)).fetchone():
            continue
        headers, rows, _dialect = read_csv(path)
        date_header = find_header(headers, "date")
        label_header = find_header(headers, "label")
        amount_header = find_header(headers, "amount")
        debit_header = find_header(headers, "debit")
        credit_header = find_header(headers, "credit")
        category_header = find_header(headers, "category")
        source_header = find_header(headers, "source")
        if not label_header or not (amount_header or debit_header or credit_header):
            raise ValueError(f"{path.name}: colonnes attendues Date, Libellé, Montant ou Débit/Crédit")

        existing_bank_transactions = {
            transaction_fingerprint(row["date"], row["label"], row["amount"], row["type"])
            for row in connection.execute(
                "SELECT date, label, amount, type FROM transactions WHERE source_file LIKE 'RELEVE_%'"
            )
        }
        for row_number, row in enumerate(rows, start=2):
            label = str(row.get(label_header, "")).strip().replace("\n", " ")
            amount = parse_amount(row.get(amount_header, "")) if amount_header else parse_amount(row.get(credit_header, "")) - parse_amount(row.get(debit_header, ""))
            if not label or amount == 0:
                continue
            normalized_label = normalize(label)
            matching_rule = next((rule for rule in rules if any(normalize(needle) in normalized_label for needle in rule.get("match", []))), None)
            category = str(row.get(category_header, "")).strip() if category_header else ""
            category = category or (matching_rule or {}).get("category", "Divers")
            transaction_type = (matching_rule or {}).get("type") or ("Recettes" if amount >= 0 else "Dépenses")
            source = str(row.get(source_header, "")).strip() if source_header else path.name
            parsed_date = parse_date(row.get(date_header, "")) if date_header else None
            if is_bank_statement(path.name):
                fingerprint = transaction_fingerprint(parsed_date, label, amount, transaction_type)
                if fingerprint in existing_bank_transactions:
                    continue
                existing_bank_transactions.add(fingerprint)
                if parsed_date:
                    planned = find_planned_transaction(connection, label, amount, transaction_type, parsed_date[:7])
                    if planned:
                        connection.execute("""
                            UPDATE transactions
                            SET source_file = ?, source_row = ?, date = ?, assignment_month = NULL,
                                label = ?, amount = ?, category = ?, type = ?, source = ?, is_planned = 0
                            WHERE id = ?
                        """, (path.name, row_number, parsed_date, label, amount, category, transaction_type, source, planned["id"]))
                        continue
            connection.execute("""
                INSERT INTO transactions(source_file, source_row, date, label, amount, category, type, source, assignment_month)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (path.name, row_number, parsed_date, label, amount, category, transaction_type, source, None))

        connection.execute("INSERT INTO imports(source_file, imported_at) VALUES (?, datetime('now'))", (path.name,))
        connection.commit()
        shutil.move(str(path), str(IMPORTED_DIR / path.name))
        imported_count += 1
    return imported_count


class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/csv-files":
            self.send_csv_file_list()
            return
        if parsed.path == "/api/transactions":
            self.send_transactions()
            return
        if parsed.path == "/api/categories":
            self.send_categories()
            return
        if parsed.path == "/api/planning":
            month = parse_qs(parsed.query).get("month", [date.today().strftime("%Y-%m")])[0]
            if not valid_month(month):
                self.send_json(400, {"error": "Le mois doit être au format AAAA-MM."})
                return
            connection = initialize_database()
            try:
                self.send_json(200, planning_payload(connection, month))
            finally:
                connection.close()
            return
        super().do_GET()

    def do_POST(self) -> None:
        if urlparse(self.path).path == "/api/categories":
            self.create_category()
            return
        self.send_error(404)

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        transaction_match = re.match(r"^/api/transactions/(\d+)$", parsed.path)
        if transaction_match:
            self.update_transaction(int(transaction_match.group(1)))
            return
        planning_match = re.match(r"^/api/planning/([a-f0-9]{64})/(\d{4}-\d{2})$", parsed.path)
        if planning_match:
            self.update_planning_occurrence(planning_match.group(1), planning_match.group(2))
            return
        match = re.match(r"^/api/csv-files/([^/]+)/rows/(\d+)$", parsed.path)
        if not match:
            self.send_error(404)
            return
        self.update_csv_row(unquote(match.group(1)), int(match.group(2)))

    def do_DELETE(self) -> None:
        planning_match = re.match(r"^/api/planning/([a-f0-9]{64})$", urlparse(self.path).path)
        if planning_match:
            self.delete_planning_operation(planning_match.group(1))
            return
        self.send_error(404)

    def send_csv_file_list(self) -> None:
        DATA_DIR.mkdir(exist_ok=True)
        files = [
            {
                "name": path.name,
                "url": f"/data/{path.name}",
                "size": path.stat().st_size,
            }
            for path in sorted(DATA_DIR.glob("*.csv"))
            if path.is_file()
        ]
        payload = json.dumps(files, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_transactions(self) -> None:
        connection = initialize_database()
        try:
            import_pending_files(connection)
            rows = connection.execute("SELECT id, date, assignment_month, label, amount, category, type, source, source_file, source_row, is_planned FROM transactions ORDER BY date DESC, id DESC").fetchall()
            self.send_json(200, {"transactions": [dict(row) for row in rows]})
        finally:
            connection.close()

    def send_categories(self) -> None:
        connection = initialize_database()
        try:
            self.send_json(200, categories_payload(connection))
        finally:
            connection.close()

    def create_category(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                self.send_json(400, {"error": "Le corps de la requête doit être un objet JSON."})
                return
            name = str(payload.get("name", "")).strip()
            category_type = str(payload.get("type", "")).strip()
            if not name or len(name) > 80:
                self.send_json(400, {"error": "Le nom de catégorie est requis (80 caractères maximum)."})
                return
            if category_type not in ("Recettes", "Dépenses"):
                self.send_json(400, {"error": "Le type doit être Recettes ou Dépenses."})
                return

            connection = initialize_database()
            try:
                existing_categories = connection.execute("SELECT name FROM categories").fetchall()
                if any(normalize(row["name"]) == normalize(name) for row in existing_categories):
                    self.send_json(409, {"error": "Une catégorie portant ce nom existe déjà."})
                    return
                connection.execute("INSERT INTO categories(name, type) VALUES (?, ?)", (name, category_type))
                connection.commit()
            finally:
                connection.close()
            self.send_json(201, {"category": {"name": name, "type": category_type}})
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as error:
            self.send_json(400, {"error": f"Requête invalide: {error}"})
        except sqlite3.IntegrityError:
            self.send_json(409, {"error": "Une catégorie portant ce nom existe déjà."})

    def update_planning_occurrence(self, operation_key: str, month: str) -> None:
        try:
            if not valid_month(month):
                self.send_json(400, {"error": "Le mois doit être au format AAAA-MM."})
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("completed"), bool):
                self.send_json(400, {"error": "Le champ completed doit être un booléen."})
                return

            connection = initialize_database()
            try:
                operations = detect_recurring_operations(connection)
                operation = next((item for item in operations if item["key"] == operation_key), None)
                if operation is None:
                    self.send_json(404, {"error": "Cette opération régulière n'existe plus."})
                    return

                previous = connection.execute(
                    "SELECT transaction_id FROM recurring_occurrences WHERE operation_key = ? AND month = ?",
                    (operation_key, month),
                ).fetchone()
                transaction_id = None
                if payload["completed"]:
                    actual = find_real_occurrence(connection, operation, month)
                    if actual:
                        transaction_id = actual["id"]
                        if previous and previous["transaction_id"] and previous["transaction_id"] != transaction_id:
                            connection.execute(
                                "DELETE FROM transactions WHERE id = ? AND is_planned = 1",
                                (previous["transaction_id"],),
                            )
                    else:
                        planned = connection.execute(
                            "SELECT id FROM transactions WHERE source_file = ? AND source_row = 1 AND is_planned = 1",
                            (f"__planning__{operation_key}__{month}",),
                        ).fetchone()
                        if planned:
                            transaction_id = planned["id"]
                        else:
                            occurred_date = date.today().isoformat()
                            if occurred_date[:7] != month:
                                occurred_date = f"{month}-01"
                            cursor = connection.execute("""
                                INSERT INTO transactions(
                                    source_file, source_row, date, assignment_month, label, amount,
                                    category, type, source, is_planned
                                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'Planification', 1)
                            """, (
                                f"__planning__{operation_key}__{month}", occurred_date, month,
                                operation["label"], operation["amount"], operation["category"], operation["type"],
                            ))
                            transaction_id = cursor.lastrowid
                elif previous and previous["transaction_id"]:
                    transaction = connection.execute(
                        "SELECT is_planned FROM transactions WHERE id = ?",
                        (previous["transaction_id"],),
                    ).fetchone()
                    if transaction and not transaction["is_planned"]:
                        self.send_json(409, {
                            "error": "Cette écriture provient d'un import bancaire et sera conservée dans la synthèse."
                        })
                        return
                    if transaction:
                        connection.execute(
                            "DELETE FROM transactions WHERE id = ? AND is_planned = 1",
                            (previous["transaction_id"],),
                        )

                connection.execute("""
                    INSERT INTO recurring_occurrences(operation_key, month, completed, transaction_id)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(operation_key, month) DO UPDATE SET
                        completed = excluded.completed,
                        transaction_id = excluded.transaction_id
                """, (operation_key, month, int(payload["completed"]), transaction_id))
                connection.commit()
            finally:
                connection.close()
            self.send_json(200, {"ok": True, "completed": payload["completed"], "transaction_id": transaction_id})
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as error:
            self.send_json(400, {"error": f"Requête invalide: {error}"})
        except Exception as error:
            self.send_json(500, {"error": str(error)})

    def delete_planning_operation(self, operation_key: str) -> None:
        connection = initialize_database()
        try:
            operation = next(
                (item for item in detect_recurring_operations(connection) if item["key"] == operation_key),
                None,
            )
            suppressed = connection.execute(
                "SELECT 1 FROM recurring_operation_suppressions WHERE operation_key = ?",
                (operation_key,),
            ).fetchone()
            if operation is None and not suppressed:
                self.send_json(404, {"error": "Cette opération régulière n'existe plus."})
                return
            connection.execute(
                "INSERT OR IGNORE INTO recurring_operation_suppressions(operation_key) VALUES (?)",
                (operation_key,),
            )
            connection.commit()
        except Exception as error:
            self.send_json(500, {"error": str(error)})
            return
        finally:
            connection.close()
        self.send_json(200, {"ok": True})

    def send_json(self, status: int, data: dict[str, object]) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def update_csv_row(self, file_name: str, row_number: int) -> None:
        try:
            path = (DATA_DIR / Path(file_name).name).resolve()
            path.relative_to(DATA_DIR.resolve())
            if path.suffix.lower() != ".csv" or not path.exists():
                self.send_json(404, {"error": "CSV file not found"})
                return

            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            label = str(payload.get("label", "")).strip()
            category = str(payload.get("category", "")).strip()
            if not label or not category:
                self.send_json(400, {"error": "Label and category are required"})
                return

            headers, rows, dialect = read_csv(path)
            data_index = row_number - 2
            if data_index < 0 or data_index >= len(rows):
                self.send_json(404, {"error": "CSV row not found"})
                return

            label_header = find_header(headers, "label")
            if not label_header:
                self.send_json(400, {"error": "CSV has no editable label column"})
                return

            category_header = find_header(headers, "category")
            if not category_header:
                category_header = "Catégorie"
                headers.append(category_header)
                for row in rows:
                    row[category_header] = ""

            rows[data_index][label_header] = label
            rows[data_index][category_header] = category

            with path.open("w", encoding="utf-8-sig", newline="") as csv_file:
                writer = csv.DictWriter(csv_file, fieldnames=headers, delimiter=dialect.delimiter)
                writer.writeheader()
                writer.writerows(rows)

            self.send_json(200, {"ok": True})
        except Exception as error:
            self.send_json(500, {"error": str(error)})

    def update_transaction(self, transaction_id: int) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            label = str(payload.get("label", "")).strip()
            category = str(payload.get("category", "")).strip()
            assignment_month = payload.get("assignment_month")
            if assignment_month == "":
                assignment_month = None
            if assignment_month is not None and not re.fullmatch(r"\d{4}-\d{2}", str(assignment_month)):
                self.send_json(400, {"error": "Assignment month must use YYYY-MM format"})
                return
            if not label or not category:
                self.send_json(400, {"error": "Label and category are required"})
                return
            connection = initialize_database()
            try:
                cursor = connection.execute("UPDATE transactions SET label = ?, category = ?, assignment_month = ? WHERE id = ?", (label, category, assignment_month, transaction_id))
                connection.commit()
            finally:
                connection.close()
            if cursor.rowcount == 0:
                self.send_json(404, {"error": "Transaction not found"})
                return
            self.send_json(200, {"ok": True})
        except Exception as error:
            self.send_json(500, {"error": str(error)})

    def translate_path(self, path: str) -> str:
        parsed_path = unquote(urlparse(path).path)
        resolved = Path(super().translate_path(parsed_path)).resolve()
        try:
            resolved.relative_to(ROOT)
        except ValueError:
            return str(ROOT / "dashboard.html")
        return str(resolved)


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 8765), DashboardHandler)
    print("Dashboard available at http://localhost:8765/dashboard.html")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())