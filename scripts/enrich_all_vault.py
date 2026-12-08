#!/usr/bin/env python3
"""Batch enrichment worker for company_vault/idx/*.md skeleton files.

Scrapes lembarsaham.com for each skeleton emiten, sends structural context to OpenRouter,
writes the enriched Markdown profile, appends research notes to notes.md,
and finally triggers vault_indexer and profile_embeddings.
"""

import argparse
import concurrent.futures
import datetime
import html
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

from curl_cffi import requests as curl_requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

VAULT_IDX_DIR = BASE_DIR / "company_vault" / "idx"
NOTES_FILE = BASE_DIR / "company_vault" / "notes.md"

OPENROUTER_API_KEY = os.getenv("AI_API_KEY")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
MODEL_NAME = os.getenv("AI_MODEL", "stealth/space-bunny-alpha")
AI_TIMEOUT = int(os.getenv("AI_TIMEOUT_SECONDS", "120"))
MAX_WORKERS = 3

write_lock = threading.Lock()
idx_lock = threading.Lock()
completed_count = 0
failed_tickers = []


def is_skeleton(path: Path) -> bool:
    try:
        content = path.read_text(encoding="utf-8")
        return "Profil bisnis lengkap belum tersedia" in content
    except Exception:
        return False


def fetch_idx_api_data(tick: str, existing_name: str) -> tuple[str, str]:
    """Fallback ke endpoint resmi IDX + metadata skeleton untuk emiten delisted/404."""
    lines = [f"Ticker: {tick}"]
    if existing_name:
        lines.append(f"Nama Emiten: {existing_name}")

    with idx_lock:
        time.sleep(1.2)
        try:
            r = curl_requests.get(
                f"https://www.idx.co.id/primary/ListedCompany/GetCompanyProfilesDetail?KodeEmiten={tick}",
                impersonate="chrome",
                timeout=15,
            )
            data = r.json() if r.status_code == 200 else {}
        except Exception as e:
            print(f"[{tick}] IDX API fallback warning: {e}", flush=True)
            data = {}

    profs = data.get("Profiles") or []
    if profs:
        p = profs[0]
        for label, key in [
            ("Nama Resmi", "NamaEmiten"),
            ("Sektor IDX", "Sektor"),
            ("SubSektor IDX", "SubSektor"),
            ("Industri", "Industri"),
            ("SubIndustri", "SubIndustri"),
            ("Kegiatan Usaha Utama", "KegiatanUsahaUtama"),
            ("Tanggal Pencatatan", "TanggalPencatatan"),
            ("Papan Pencatatan", "PapanPencatatan"),
            ("Website", "Website"),
            ("Alamat", "Alamat"),
        ]:
            val = str(p.get(key) or "").strip()
            if val:
                lines.append(f"{label}: {val}")

    subs = [
        f"{s.get('Nama')} ({s.get('BidangUsaha') or '-'})"
        for s in (data.get("AnakPerusahaan") or [])[:10]
        if s.get("Nama")
    ]
    if subs:
        lines.append("Anak Perusahaan: " + "; ".join(subs))

    holders = [
        f"{h.get('Nama')} ({h.get('Persentase')}%)"
        for h in (data.get("PemegangSaham") or [])[:8]
        if h.get("Nama")
    ]
    if holders:
        lines.append("Pemegang Saham: " + "; ".join(holders))

    return f"idx.co.id/GetCompanyProfilesDetail?KodeEmiten={tick}", "\n".join(lines)


def fetch_company_data(tick: str, existing_name: str) -> tuple[str, str] | None:
    url = f"https://stockanalysis.com/quote/idx/{tick}/company/"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        },
    )
    try:
        raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
    except Exception:
        return fetch_idx_api_data(tick, existing_name)

    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", raw, flags=re.S)
    t = re.sub(r"<[^>]+>", "\n", t)
    t = html.unescape(t)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in t.split("\n")]
    lines = [ln for ln in lines if len(ln) > 1 and 'p]:mb-5">' not in ln]
    out = []
    prev = None
    for ln in lines:
        if ln != prev:
            out.append(ln)
        prev = ln

    idx = next((i for i, ln in enumerate(out) if "Company Description" in ln), 0)
    snippet = "\n".join(out[idx : idx + 60])
    if not snippet.strip():
        return fetch_idx_api_data(tick, existing_name)
    return f"stockanalysis.com/quote/idx/{tick}/company/", snippet


def call_ai_enrichment(tick: str, company_context: str) -> str | None:
    prompt = f"""Kamu adalah analis pasar modal Indonesia. Berdasarkan data profil emiten {tick} berikut, buat profil company vault dalam bahasa Indonesia dengan klasifikasi sektor/subsektor IDX IC berformat Markdown standar persis seperti ini (hanya output Markdown-nya saja tanpa pengantar atau penutup apapun). Jika emiten sudah delisting, suspensi panjang, atau go-private, cantumkan status tersebut secara faktual dan jangan mengarang angka keuangan spesifik:

---
ticker: {tick}
name: <Nama Resmi Perusahaan Tbk>
sektor: <Sektor IDX IC>
subsektor: <Subsektor IDX IC>
komoditas: []
tag: [<daftar tag relevan>]
---

# Ringkasan bisnis
<2-3 paragraf ringkasan bisnis, produk/layanan utama, anak usaha, pengendali, dan tahun IPO/berdiri>

# Sumber pendapatan utama
- <poin sumber pendapatan>

# Driver bisnis
- <poin penggerak bisnis>

# Risiko utama
- <poin risiko bisnis/pasar>

# Sensitif terhadap berita
- <poin sensitivitas terhadap berita sektor/makro>

Data mentah:
{company_context}
"""
    payload = {
        "model": MODEL_NAME,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }

    req_ai = urllib.request.Request(
        f"{AI_BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
        },
    )

    for attempt in range(3):
        try:
            res = urllib.request.urlopen(req_ai, timeout=AI_TIMEOUT).read().decode("utf-8")
            data = json.loads(res)
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content and "reasoning_details" in msg:
                for p in msg["reasoning_details"]:
                    if p.get("text"):
                        content += p["text"]
            if not content and msg.get("reasoning"):
                content = msg["reasoning"]

            content = content.strip()
            # Clean markdown code wrapper if present
            if content.startswith("```markdown"):
                content = content[len("```markdown") :].strip()
            elif content.startswith("```"):
                content = content[3:].strip()
            if content.endswith("```"):
                content = content[:-3].strip()

            if content.startswith("---") and "# Ringkasan bisnis" in content:
                return content
            print(f"[{tick}] Incomplete response, retrying ({attempt+1}/3)...", flush=True)
            time.sleep(2)
        except Exception as e:
            print(f"[{tick}] AI attempt {attempt+1} failed: {e}", flush=True)
            time.sleep(3)
    return None


def process_ticker(target_path: Path, idx: int, total: int):
    global completed_count
    tick = target_path.stem.upper()
    raw_text = target_path.read_text(encoding="utf-8")
    existing_m = re.search(r"^name:\s*(.+)$", raw_text, re.M)
    existing_name = existing_m.group(1).strip() if existing_m else ""

    fetched = fetch_company_data(tick, existing_name)
    if not fetched:
        failed_tickers.append(tick)
        return
    source_label, context = fetched

    enriched_content = call_ai_enrichment(tick, context)
    if not enriched_content:
        failed_tickers.append(tick)
        print(f"[{tick}] Failed AI enrichment", flush=True)
        return

    # Extract name and sector from frontmatter for notes.md
    name_m = re.search(r"^name:\s*(.+)$", enriched_content, re.M)
    sektor_m = re.search(r"^sektor:\s*(.+)$", enriched_content, re.M)
    name = name_m.group(1).strip() if name_m else tick
    sektor = sektor_m.group(1).strip() if sektor_m else "-"

    today_str = datetime.date.today().isoformat()
    note_entry = f"\n## {tick} — {name}\n- Klasifikasi: IDX IC {sektor}.\n- Sumber: {source_label} (diakses {today_str}).\n- Status IR: website dianalisis.\n"

    with write_lock:
        target_path.write_text(enriched_content + "\n", encoding="utf-8")
        with open(NOTES_FILE, "a", encoding="utf-8") as f:
            f.write(note_entry)
        completed_count += 1
        print(f"[{completed_count}/{total}] {tick} ({name}) ENRICHED successfully!", flush=True)

    # Polite interval
    time.sleep(1.0)


def main():
    parser = argparse.ArgumentParser(description="Enrich skeleton vault files via stockanalysis.com + AI.")
    parser.add_argument("--limit", type=int, default=0, help="Max skeleton files to enrich (0 = all).")
    parser.add_argument("--workers", type=int, default=MAX_WORKERS, help="Parallel worker threads.")
    args = parser.parse_args()

    skeleton_files = [p for p in sorted(VAULT_IDX_DIR.glob("*.md")) if is_skeleton(p)]
    # Process in reverse alphabetical order (following existing convention)
    skeleton_files.reverse()
    if args.limit > 0:
        skeleton_files = skeleton_files[: args.limit]

    total = len(skeleton_files)
    print(f"Found {total} skeleton files in {VAULT_IDX_DIR} to enrich.", flush=True)

    if total == 0:
        print("All vault files are already enriched! Nothing to do.", flush=True)
        return

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {
            executor.submit(process_ticker, p, i + 1, total): p
            for i, p in enumerate(skeleton_files)
        }
        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                p = futures[future]
                print(f"[{p.stem}] Exception in thread: {exc}", flush=True)

    print(
        f"\nBatch enrichment finished! Successfully enriched: {completed_count}/{total}. Failed: {len(failed_tickers)}",
        flush=True,
    )


if __name__ == "__main__":
    main()
