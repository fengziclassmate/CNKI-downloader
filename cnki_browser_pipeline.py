import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from urllib.parse import urljoin


ROOT = Path(__file__).resolve().parent
QUERY_ROOT = ROOT / "kg_retrieval"
PROFILE_DIR = ROOT / "browser_profile" / "cnki"
DEFAULT_CAJ2PDF_EXE = ROOT / "tools" / "caj2pdf" / "external" / "caj2pdf.exe"
DEFAULT_MUTOOL_EXE = ROOT / "tools" / "caj2pdf" / "external" / "mutool.exe"
KG_ROOT = Path(r"C:\Users\25371\Desktop\multiAgents\data\CNKI_AKG")
RUN_ROOT = KG_ROOT / "_browser_runs"
VERIFICATION_POLL_SECONDS = 5
VERIFICATION_COOLDOWN_SECONDS = 20
VERIFICATION_MAX_WAIT_SECONDS = 600
MANUAL_VERIFICATION_GRACE_SECONDS = 120
VERIFICATION_GLOBAL_CONFIRM_UNTIL = 0.0
VERIFICATION_CONFIRM_UNTIL: Dict[int, float] = {}
CNKI_NO_PROXY_DOMAINS = (
    "localhost",
    "127.0.0.1",
    ".cnki.net",
    ".cnki.com.cn",
    ".cnki.net.cn",
    "kns.cnki.net",
    "bar.cnki.net",
    "docgateway.cnki.net",
)

JOBS = {
    "Gov": {
        "query_file": QUERY_ROOT / "queries_gov.tsv",
        "target_dir": KG_ROOT / "gov_knowledge",
    },
    "Market": {
        "query_file": QUERY_ROOT / "queries_market.tsv",
        "target_dir": KG_ROOT / "market_knowledge",
    },
    "Citizen": {
        "query_file": QUERY_ROOT / "queries_citizen.tsv",
        "target_dir": KG_ROOT / "citizen_knowledge",
    },
}


def normalize_cnki_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch) not in {"Cf", "Cc", "Cs"})
    text = re.sub(r"\s+", "", text)
    text = text.replace("—", "-").replace("–", "-").replace("－", "-")
    text = text.replace("：", ":").replace("；", ";").replace("，", ",")
    return text.lower()


def sanitize_filename(name: str) -> str:
    stem = "".join(ch for ch in unicodedata.normalize("NFKC", str(name or "")) if unicodedata.category(ch) not in {"Cf", "Cc", "Cs"})
    cleaned = re.sub(r'[\\/:*?"<>|]', "", stem).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "query"


def parse_queries(path: Path) -> List[Dict[str, Optional[str]]]:
    queries: List[Dict[str, Optional[str]]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) == 1:
            queries.append({"field": "keyword", "query": parts[0], "source": None})
        elif len(parts) == 2:
            queries.append({"field": parts[0], "query": parts[1], "source": None})
        else:
            queries.append({"field": parts[0], "query": parts[1], "source": parts[2] or None})
    return queries


def normalize_limit(value: int, default: int, maximum: int, label: str) -> int:
    if value == 0:
        return 0
    if value < 0:
        return default
    if maximum > 0 and value > maximum:
        print(f"{label}={value} is too large; capped to {maximum}.")
        return maximum
    return value


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def build_browser_env(no_proxy: bool) -> Dict[str, str]:
    env = dict(os.environ)
    if not no_proxy:
        return env
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    no_proxy_value = ",".join(CNKI_NO_PROXY_DOMAINS)
    env["NO_PROXY"] = no_proxy_value
    env["no_proxy"] = no_proxy_value
    return env


def default_query_state(query: str, file_type: str) -> Dict[str, object]:
    return {
        "query": query,
        "file_type": file_type,
        "query_status": "new",
        "items": {},
        "last_completed_page": 0,
        "last_seen_total_pages": 0,
        "total_count": 0,
        "updated_at": None,
        "completed_at": None,
    }


def ensure_query_state(state: Dict[str, object], query: str, file_type: str) -> Dict[str, object]:
    state.setdefault("query", query)
    state.setdefault("file_type", file_type)
    state.setdefault("query_status", "new")
    state.setdefault("items", {})
    state.setdefault("last_completed_page", 0)
    state.setdefault("last_seen_total_pages", 0)
    state.setdefault("total_count", 0)
    state.setdefault("updated_at", None)
    state.setdefault("completed_at", None)
    return state


def state_items(state: Dict[str, object]) -> Dict[str, Dict[str, object]]:
    items = state.get("items", {})
    return items if isinstance(items, dict) else {}


def retryable_state_records(state: Dict[str, object], retry_failed: bool) -> List[Dict[str, object]]:
    records = []
    for key, record in state_items(state).items():
        if not isinstance(record, dict):
            continue
        status = record.get("status")
        existing_file = record.get("file")
        if status == "done" and existing_file and Path(str(existing_file)).exists():
            continue
        if status == "failed" and not retry_failed:
            continue
        if record.get("href"):
            records.append({
                "key": key,
                "title": record.get("title") or "download",
                "href": record.get("href"),
                "index": len(records) + 1,
                "status": status,
                "error": record.get("error") or "",
            })
    return records


def done_files_from_state(state: Dict[str, object]) -> List[Path]:
    files: List[Path] = []
    for record in state_items(state).values():
        if not isinstance(record, dict):
            continue
        file_path = record.get("file")
        if record.get("status") == "done" and file_path and Path(str(file_path)).exists():
            files.append(Path(str(file_path)))
    return files


def find_existing_literature(title: str, pdfs: List[Path], cajs: List[Path]) -> Optional[Path]:
    normalized_title = normalize_cnki_text(title)
    if not normalized_title:
        return None
    for file_path in pdfs:
        stem = normalize_cnki_text(file_path.stem)
        if normalized_title in stem or stem in normalized_title:
            return file_path
    for file_path in cajs:
        stem = normalize_cnki_text(file_path.stem)
        if normalized_title in stem or stem in normalized_title:
            return file_path
    return None


def find_state_record_by_title(state: Dict[str, object], title: str) -> Dict[str, object]:
    normalized_title = normalize_cnki_text(title)
    if not normalized_title:
        return {}
    for record in state_items(state).values():
        if not isinstance(record, dict):
            continue
        if normalize_cnki_text(str(record.get("title", ""))) == normalized_title:
            return record
    return {}


def is_query_complete(state: Dict[str, object], retry_failed: bool) -> bool:
    if state.get("query_status") not in {"complete", "limit_reached"}:
        return False
    return len(retryable_state_records(state, retry_failed=retry_failed)) == 0


def resume_start_page_from_state(state: Dict[str, object], retry_failed: bool) -> int:
    pages = []
    for record in state_items(state).values():
        status = record.get("status")
        if status == "done":
            continue
        if status == "failed" and not retry_failed:
            continue
        try:
            page_number = int(record.get("page") or 0)
        except Exception:
            page_number = 0
        if page_number > 0:
            pages.append(page_number)
    if pages:
        return max(1, min(pages))
    try:
        return max(1, int(state.get("last_completed_page") or 0) + 1)
    except Exception:
        return 1


def build_link_key(href: Optional[str], title: str, index: int) -> str:
    normalized_title = normalize_cnki_text(title)
    if normalized_title:
        return f"title:{normalized_title}"
    if href:
        return href
    return f"index:{index}"


async def wait_for_user(message: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, input, message)


async def safe_cancel_tasks(tasks: Iterable[asyncio.Task]) -> None:
    pending = [task for task in tasks if task and not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def first_successful_task_result(tasks: Iterable[asyncio.Task]):
    for task in tasks:
        if task.cancelled():
            continue
        try:
            return task.result()
        except Exception:
            continue
    return None


async def first_visible_locator(page, selectors: Iterable[str]):
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible(timeout=1000):
                return locator
        except Exception:
            continue
    return None


async def fill_search_box(page, query: str) -> None:
    selectors = [
        "input#txt_search",
        ".search-main input.search-input",
        "input[name='txt_SearchText']",
        "input#txt_SearchText",
        "input.search-input",
        "input[placeholder*='检索']",
        "input[placeholder*='请输入']",
        "input[type='text']",
        "textarea",
    ]
    locator = await first_visible_locator(page, selectors)
    if locator is None:
        raise RuntimeError("Could not find a visible CNKI search input.")
    await locator.click()
    await locator.fill(query)


async def click_search(page) -> bool:
    selectors = [
        ".search-main input.search-btn",
        "input.search-btn",
        ".input-box input.search-btn",
        "#btnSearch",
        "input[type='button'][value*='检索']",
        "button:has-text('检索')",
    ]
    locator = await first_visible_locator(page, selectors)
    if locator is None:
        await page.keyboard.press("Enter")
    else:
        await locator.click()
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    ready = await wait_for_result_ready(page, timeout_ms=30000)
    if ready:
        return True

    # Some CNKI search pages bind Enter more reliably than the icon click.
    input_locator = await first_visible_locator(page, ["input#txt_search", ".search-main input.search-input", "input.search-input"])
    if input_locator is not None:
        try:
            await input_locator.click()
            await page.keyboard.press("Enter")
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            return await wait_for_result_ready(page, timeout_ms=30000)
        except Exception:
            pass
    return False


async def wait_for_result_ready(page, timeout_ms: int = 30000) -> bool:
    selectors = [
        "table.result-table-list",
        "a.downloadlink.icon-download",
        "td.operat a.downloadlink",
        "#totalCnt",
        "#PageNext",
        ".countPageMark",
    ]
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        await ensure_not_verification(page)
        for selector in selectors:
            try:
                if await page.locator(selector).count():
                    return True
            except Exception:
                continue
        await page.wait_for_timeout(1000)
    print("Result page readiness timed out; continue with current DOM state.")
    return False


async def get_main_page(context, current_page=None):
    for opened_page in list(context.pages):
        if (
            current_page is not None
            and opened_page == current_page
            and not opened_page.is_closed()
            and not await is_unwanted_search_popup(opened_page)
        ):
            return current_page
    for opened_page in list(context.pages):
        if not opened_page.is_closed() and not await is_unwanted_search_popup(opened_page):
            return opened_page
    return await context.new_page()


async def is_verification_page(page) -> bool:
    try:
        url = page.url.lower()
        body_text = await page.locator("body").inner_text(timeout=1000)
    except Exception:
        return False

    visible_markers = (
        "安全验证",
        "拖动滑块",
        "请完成验证",
        "请按住滑块",
        "刷新验证码",
        "切换无障碍验证",
        "智能验证",
    )
    if any(marker in body_text for marker in visible_markers):
        return True

    # Normal CNKI pages may include captcha SDK strings in source. Only visible widgets count.
    widget_selectors = (
        "iframe[src*='turing.captcha']",
        "iframe[src*='captcha.gtimg.com']",
        "iframe[id*='tCaptcha']",
        "iframe[class*='tcaptcha']",
        "#tCaptchaIframe",
        "[class*='tencent-captcha-dy__verify-slider-area']",
        "[class*='tencent-captcha-dy__slider-block']",
        "[class*='tencent-captcha-dy__footer-title']",
        "[class*='captcha-slider']",
        "[class*='geetest']",
        ".nc-lang-cnt",
        "#nc_1_n1z",
    )
    for selector in widget_selectors:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible(timeout=300):
                return True
        except Exception:
            continue

    normal_selectors = (
        "table.result-table-list",
        "a.downloadlink.icon-download",
        "td.operat a.downloadlink",
        "#PageNext",
        "#totalCnt",
        "input[name='txt_SearchText']",
        "input#txt_SearchText",
    )
    for selector in normal_selectors:
        try:
            if await page.locator(selector).count():
                return False
        except Exception:
            continue

    # CNKI sometimes opens a blank/error security tab. Do not block on it.
    if "/verify/" in url or "verifycode" in url or "security" in url:
        body = body_text.strip()
        if not body:
            return False
        security_text_markers = (
            "访问异常",
            "访问过于频繁",
            "系统检测到",
            "请稍后再试",
        )
        return any(marker in body_text for marker in security_text_markers)

    return False


async def is_stalled_security_page(page) -> bool:
    try:
        url = page.url.lower()
        if not ("/verify/" in url or "verifycode" in url or "security" in url or url.startswith("about:blank") or url.startswith("chrome-error://")):
            return False
        if await is_verification_page(page):
            return False
        body_text = (await page.locator("body").inner_text(timeout=1000)).strip()
        content = (await page.content()).strip()
    except Exception:
        return False
    error_markers = (
        "无法访问此网站",
        "this site can't be reached",
        "err_",
        "来源应用不正确",
        "errormsg",
    )
    text = f"{body_text}\n{content}".lower()
    return not body_text or len(content) < 2000 or any(marker in text for marker in error_markers)


async def is_unwanted_search_popup(page) -> bool:
    try:
        url = page.url.lower()
        if "kns.cnki.net/kns8s/search" not in url:
            return False
        if await is_verification_page(page):
            return False
        useful_selectors = (
            "table.result-table-list",
            "a.downloadlink.icon-download",
            "td.operat a.downloadlink",
            "#totalCnt",
            "#PageNext",
            ".countPageMark",
        )
        for selector in useful_selectors:
            try:
                if await page.locator(selector).count():
                    return False
            except Exception:
                continue
        return True
    except Exception:
        return False


async def save_verification_snapshot(page) -> None:
    verify_dir = RUN_ROOT / "_verification"
    verify_dir.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    try:
        await page.screenshot(path=str(verify_dir / f"verification_{timestamp}.png"), full_page=True)
        (verify_dir / f"verification_{timestamp}.html").write_text(
            await page.content(),
            encoding="utf-8",
            errors="ignore",
        )
    except Exception:
        pass


async def ensure_not_verification(page, force_prompt: bool = False) -> bool:
    global VERIFICATION_GLOBAL_CONFIRM_UNTIL
    if page.is_closed():
        return False
    if not force_prompt and time.monotonic() < VERIFICATION_GLOBAL_CONFIRM_UNTIL:
        return False
    page_key = id(page)
    if not force_prompt and time.monotonic() < VERIFICATION_CONFIRM_UNTIL.get(page_key, 0):
        return False
    if not await is_verification_page(page):
        return False

    print("\nCNKI opened a security verification page or a page that looks like verification.")
    print("Complete or inspect it in the browser. When you decide it is finished or should be skipped, press Enter here to continue.")
    await save_verification_snapshot(page)
    try:
        await page.bring_to_front()
    except Exception:
        pass
    await wait_for_user("Press Enter here after manual CNKI verification/check is done...")
    confirmed_until = time.monotonic() + MANUAL_VERIFICATION_GRACE_SECONDS
    VERIFICATION_CONFIRM_UNTIL[page_key] = confirmed_until
    VERIFICATION_GLOBAL_CONFIRM_UNTIL = confirmed_until
    return True


async def ensure_context_not_verification(context, preferred_page=None) -> None:
    while True:
        if time.monotonic() < VERIFICATION_GLOBAL_CONFIRM_UNTIL:
            return
        verification_page = None
        stalled_page = None
        unwanted_page = None
        for opened_page in list(context.pages):
            try:
                if opened_page.is_closed():
                    continue
                if opened_page != preferred_page and await is_unwanted_search_popup(opened_page):
                    unwanted_page = opened_page
                    break
                if await is_verification_page(opened_page):
                    verification_page = opened_page
                    break
                if opened_page != preferred_page and await is_stalled_security_page(opened_page):
                    stalled_page = opened_page
                    break
            except Exception:
                continue

        if stalled_page is not None:
            try:
                print("Close stalled CNKI security tab and continue retrieval.")
                await stalled_page.close()
            except Exception:
                pass
            continue

        if unwanted_page is not None:
            try:
                print("Close CNKI search popup tab and continue retrieval.")
                await unwanted_page.close()
            except Exception:
                pass
            continue

        if verification_page is None:
            return

        await ensure_not_verification(verification_page)
        if preferred_page is not None and not preferred_page.is_closed():
            try:
                await preferred_page.bring_to_front()
            except Exception:
                pass


async def collect_download_links(page, file_type: str, limit: int):
    result_downloads = page.locator("a.downloadlink.icon-download, td.operat a[title='下载'], td.operat a.downloadlink")
    links = []
    seen = set()
    count = await result_downloads.count()
    for idx in range(count):
        item = result_downloads.nth(idx)
        try:
            href = await item.get_attribute("href")
            key = href or str(idx)
            if key in seen:
                continue
            seen.add(key)
            links.append(item)
            if limit > 0 and len(links) >= limit:
                return links
        except Exception:
            continue
    if links:
        return links[:limit] if limit > 0 else links

    prefer_pdf = file_type.lower() == "pdf"
    patterns = ["PDF下载", "PDF"]
    if not prefer_pdf:
        patterns = ["CAJ下载", "CAJ"]

    links = []
    seen = set()
    for pattern in patterns:
        locator = page.locator(f"a:has-text('{pattern}')")
        count = await locator.count()
        for idx in range(count):
            item = locator.nth(idx)
            try:
                href = await item.get_attribute("href")
                text = (await item.inner_text()).strip()
                key = href or text or str(idx)
                if key in seen:
                    continue
                if await item.is_visible(timeout=500):
                    seen.add(key)
                    links.append(item)
                if limit > 0 and len(links) >= limit:
                    return links
            except Exception:
                continue
    return links[:limit] if limit > 0 else links


async def collect_download_items(page, file_type: str, limit: int) -> List[Dict[str, object]]:
    links = await collect_download_links(page, file_type=file_type, limit=limit)
    items: List[Dict[str, object]] = []
    for index, link in enumerate(links, start=1):
        try:
            row = link.locator("xpath=ancestor::tr[1]")
            title_locator = row.locator("td.name a.fz14, td.name a").first
            title = ""
            if await title_locator.count():
                title = sanitize_filename((await title_locator.inner_text()).strip())
            href = await link.get_attribute("href")
            items.append({
                "index": index,
                "key": build_link_key(href, title, index),
                "title": title or f"download_{index}",
                "href": href,
                "locator": link,
            })
        except Exception:
            items.append({
                "index": index,
                "key": f"unknown:{index}",
                "title": f"download_{index}",
                "href": None,
                "locator": link,
            })
    return items


async def get_result_page_info(page) -> Dict[str, int]:
    info = {"current": 1, "total_pages": 1, "total_count": 0}
    try:
        cur = await page.locator("#curPageHid").get_attribute("value")
        if cur:
            info["current"] = int(cur)
    except Exception:
        pass
    try:
        total = await page.locator("#totalCnt").get_attribute("value")
        if total:
            info["total_count"] = int(total)
    except Exception:
        pass
    try:
        marker = await page.locator(".countPageMark").first.inner_text(timeout=1000)
        match = re.search(r"(\d+)\s*/\s*(\d+)", marker)
        if match:
            info["current"] = int(match.group(1))
            info["total_pages"] = int(match.group(2))
    except Exception:
        pass
    return info


async def goto_next_result_page(page) -> bool:
    try:
        next_button = await first_visible_locator(
            page,
            [
                "#PageNext",
                "#Page_next_top",
                "a:has-text(\"下一页\")",
                "a:has-text(\">\")",
            ],
        )
        if next_button is None:
            return False
        page_info = await get_result_page_info(page)
        cur_page = page_info.get("current", 1)
        total_pages = page_info.get("total_pages", 1)
        if total_pages and cur_page >= total_pages:
            return False
        if not await next_button.count():
            return False
        next_page = await next_button.get_attribute("data-curpage")
        expected_next_page = int(next_page) if next_page and next_page.isdigit() else int(cur_page) + 1
        if expected_next_page <= int(cur_page):
            return False
        await next_button.scroll_into_view_if_needed(timeout=5000)
        await next_button.click()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        await ensure_not_verification(page)
        deadline = time.monotonic() + 30
        moved = False
        while time.monotonic() < deadline:
            info = await get_result_page_info(page)
            if info.get("current") == expected_next_page:
                moved = True
                break
            if info.get("current") != int(cur_page):
                moved = True
                break
            await page.wait_for_timeout(1000)
        if not moved:
            print(f"Next result page did not load after clicking page {cur_page} -> {expected_next_page}.")
            return False
        await wait_for_result_ready(page, timeout_ms=30000)
        return True
    except Exception as exc:
        print(f"Could not go to next result page: {exc}")
        return False


async def click_result_page_number(page, target_page: int) -> bool:
    page_info = await get_result_page_info(page)
    current_page = int(page_info.get("current", 1) or 1)
    best_locator = None
    best_page = 0

    anchors = page.locator("a[data-curpage]")
    try:
        count = await anchors.count()
    except Exception:
        count = 0

    for idx in range(count):
        anchor = anchors.nth(idx)
        try:
            value = await anchor.get_attribute("data-curpage")
            if not value or not value.isdigit():
                continue
            page_number = int(value)
            if page_number <= current_page or page_number > target_page:
                continue
            if not await anchor.is_visible(timeout=500):
                continue
            if page_number > best_page:
                best_page = page_number
                best_locator = anchor
        except Exception:
            continue

    if best_locator is None:
        return False

    await best_locator.scroll_into_view_if_needed(timeout=5000)
    await best_locator.click()
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    await ensure_not_verification(page)

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        info = await get_result_page_info(page)
        if int(info.get("current", 1) or 1) >= best_page:
            await wait_for_result_ready(page, timeout_ms=30000)
            return True
        await page.wait_for_timeout(1000)

    print(f"Result page jump did not load after clicking page {current_page} -> {best_page}.")
    return False


async def goto_resume_result_page(page, target_page: int) -> bool:
    if target_page <= 1:
        return True

    await wait_for_result_ready(page, timeout_ms=30000)
    page_info = await get_result_page_info(page)
    current_page = int(page_info.get("current", 1) or 1)
    total_pages = int(page_info.get("total_pages", 1) or 1)
    if total_pages > 0:
        target_page = min(target_page, total_pages)
    if current_page >= target_page:
        return True

    print(f"Resume page-level progress: jump from result page {current_page} to {target_page}.")
    seen_pages = set()
    while current_page < target_page:
        if current_page in seen_pages:
            print(f"Resume page jump stopped because page {current_page} repeated.")
            return False
        seen_pages.add(current_page)

        moved = await click_result_page_number(page, target_page)
        if not moved:
            moved = await goto_next_result_page(page)
        if not moved:
            print(f"Resume page jump failed before page {target_page}; continue from current page {current_page}.")
            return False

        page_info = await get_result_page_info(page)
        current_page = int(page_info.get("current", current_page) or current_page)
        if current_page >= target_page:
            print(f"Resume page-level progress reached result page {current_page}.")
            return True

    return True


async def save_download(download, target_dir: Path, fallback_name: str) -> Path:
    filename = sanitize_filename(download.suggested_filename or fallback_name)
    target = target_dir / filename
    if target.exists():
        return target
    await download.save_as(str(target))
    return target


async def request_download_from_href(page, href: Optional[str], target_dir: Path, fallback_name: str) -> Optional[Path]:
    if not href or href.lower().startswith("javascript"):
        return None
    url = urljoin(page.url, href)
    try:
        response = await page.context.request.get(
            url,
            timeout=20000,
            headers={
                "referer": page.url,
                "accept": "application/pdf,application/octet-stream,*/*",
            },
        )
    except Exception as exc:
        message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        print(f"Direct download request failed, will fall back if possible: {message}")
        return None
    if not response.ok:
        return None
    if "errormsg" in response.url.lower() or "ErrorMsg.html" in response.url:
        print(f"CNKI rejected direct download source for: {fallback_name}")
        return None
    headers = response.headers
    content_type = headers.get("content-type", "").lower()
    disposition = headers.get("content-disposition", "").lower()
    if "text/html" in content_type:
        return None
    if "pdf" not in content_type and "application/octet-stream" not in content_type and "attachment" not in disposition:
        return None
    suffix = ".pdf" if "pdf" in content_type or fallback_name.lower().endswith(".pdf") else Path(fallback_name).suffix
    filename = sanitize_filename(fallback_name if Path(fallback_name).suffix else f"{fallback_name}{suffix}")
    target = target_dir / filename
    target.write_bytes(await response.body())
    return target


async def save_debug_snapshot(page, query_dir: Path, name: str) -> None:
    await page.screenshot(path=str(query_dir / f"{name}.png"), full_page=True)
    (query_dir / f"{name}.html").write_text(await page.content(), encoding="utf-8", errors="ignore")


async def close_extra_pages(context, keep_page) -> None:
    for opened_page in list(context.pages):
        if opened_page != keep_page:
            try:
                if await is_unwanted_search_popup(opened_page):
                    await opened_page.close()
                    continue
                if await is_stalled_security_page(opened_page):
                    await opened_page.close()
                    continue
                if await is_verification_page(opened_page):
                    continue
                await opened_page.close()
            except Exception:
                pass


async def try_download_link(page, link, query_dir: Path, file_type: str, index: int, title: str = "") -> Optional[Path]:
    href = await link.get_attribute("href")
    fallback_name = f"{sanitize_filename(title) or f'download_{index}'}.{file_type.lower()}"

    direct = await request_download_from_href(page, href, query_dir, fallback_name)
    if direct:
        return direct

    for attempt in range(1):
        download_task = asyncio.create_task(page.wait_for_event("download", timeout=60000))
        popup_task = asyncio.create_task(page.context.wait_for_event("page", timeout=15000))
        try:
            await link.click()
            done, pending = await asyncio.wait(
                {download_task, popup_task},
                timeout=60000,
                return_when=asyncio.FIRST_COMPLETED,
            )
            await safe_cancel_tasks(pending)

            if download_task in done and not download_task.cancelled():
                download = await first_successful_task_result([download_task])
                if download is None:
                    return None
                target = await save_download(download, query_dir, fallback_name)
                await close_extra_pages(page.context, page)
                return target

            if popup_task in done and not popup_task.cancelled():
                popup = await first_successful_task_result([popup_task])
                if popup is None:
                    return None
                try:
                    await popup.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass

                popup_download_tasks = [
                    asyncio.create_task(page.wait_for_event("download", timeout=VERIFICATION_MAX_WAIT_SECONDS * 1000)),
                    asyncio.create_task(popup.wait_for_event("download", timeout=VERIFICATION_MAX_WAIT_SECONDS * 1000)),
                ]
                try:
                    await popup.bring_to_front()
                except Exception:
                    pass
                print(f"Download item {index} opened a CNKI popup. It will stay open for manual handling.")
                print("Complete any puzzle/slider in the popup. Press Enter after each attempt. Close the popup yourself only if you want to skip this item.")
                while not popup.is_closed():
                    await wait_for_user("Press Enter after handling this CNKI download popup...")
                    done_after_popup, pending_after_popup = await asyncio.wait(
                        popup_download_tasks,
                        timeout=8000,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if done_after_popup:
                        await safe_cancel_tasks(pending_after_popup)
                        download = await first_successful_task_result(done_after_popup)
                        if download is not None:
                            target = await save_download(download, query_dir, fallback_name)
                            await popup.close()
                            await close_extra_pages(page.context, page)
                            return target
                    print(f"No download captured for item {index} yet. Continue handling the popup, or close it to skip this item.")
                await safe_cancel_tasks(popup_download_tasks)
                await close_extra_pages(page.context, page)
                return None

            direct = await request_download_from_href(page, href, query_dir, fallback_name)
            if direct:
                await close_extra_pages(page.context, page)
                return direct

            await ensure_not_verification(page)
            await close_extra_pages(page.context, page)
            if attempt == 0:
                print(f"Click fallback did not finish item {index}; skip without retry to avoid repeated CNKI verification.")
            await safe_cancel_tasks((download_task, popup_task))
        except Exception as exc:
            await safe_cancel_tasks((download_task, popup_task))
            await ensure_not_verification(page)
            await close_extra_pages(page.context, page)
            print(f"Download failed for item {index}: {exc}")

    await save_debug_snapshot(page, query_dir, f"download_failed_{index}")
    return None


async def download_item_direct(page, item: Dict[str, object], query_dir: Path, file_type: str) -> Optional[Path]:
    title = str(item["title"])
    index = int(item["index"])
    fallback_name = f"{sanitize_filename(title) or f'download_{index}'}.{file_type.lower()}"
    return await request_download_from_href(page, item.get("href"), query_dir, fallback_name)


async def download_direct_batch(page, items: List[Dict[str, object]], query_dir: Path, file_type: str, concurrency: int) -> Dict[str, Optional[Path]]:
    results: Dict[str, Optional[Path]] = {}
    semaphore = asyncio.Semaphore(max(1, concurrency))
    await ensure_context_not_verification(page.context, page)

    async def worker(item: Dict[str, object]) -> None:
        key = str(item["key"])
        async with semaphore:
            await ensure_context_not_verification(page.context, page)
            try:
                results[key] = await download_item_direct(page, item, query_dir, file_type)
            except Exception:
                results[key] = None

    await asyncio.gather(*(worker(item) for item in items))
    await ensure_context_not_verification(page.context, page)
    return results


def conversion_marker_path(file_path: Path) -> Path:
    return file_path.with_suffix(file_path.suffix + ".conversion_failed.json")


def should_skip_failed_conversion(file_path: Path, retry_failed: bool) -> bool:
    marker = conversion_marker_path(file_path)
    if retry_failed or not marker.exists():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        stat = file_path.stat()
        return data.get("size") == stat.st_size and data.get("mtime") == stat.st_mtime
    except Exception:
        return False


def write_conversion_failure(file_path: Path, stderr: str) -> None:
    try:
        stat = file_path.stat()
        size = stat.st_size
        mtime = stat.st_mtime
    except Exception:
        size = None
        mtime = None
    marker = conversion_marker_path(file_path)
    write_json(marker, {
        "caj": str(file_path),
        "size": size,
        "mtime": mtime,
        "error": stderr.strip(),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def clear_conversion_failure(file_path: Path) -> None:
    marker = conversion_marker_path(file_path)
    if marker.exists():
        try:
            marker.unlink()
        except Exception:
            pass


def cleanup_conversion_temp_files(work_dir: Path) -> None:
    for name in ("pdf.tmp", "pdf_toc.pdf"):
        temp_file = work_dir / name
        if temp_file.exists():
            try:
                temp_file.unlink()
            except Exception:
                pass


def convert_caj_file(file_path: Path, caj2pdf_exe: Path, mutool_exe: Path, retry_failed: bool = False) -> Optional[Path]:
    if file_path.suffix.lower() != ".caj":
        return None
    pdf_path = file_path.with_suffix(".pdf")
    if pdf_path.exists():
        clear_conversion_failure(file_path)
        return pdf_path
    if should_skip_failed_conversion(file_path, retry_failed):
        print(f"Skip known CAJ conversion failure: {file_path}")
        return None
    command = [
        str(caj2pdf_exe),
        "convert",
        str(file_path),
        "-o",
        str(pdf_path),
        "-m",
        str(mutool_exe),
    ]
    result = subprocess.run(command, capture_output=True, text=True, cwd=str(file_path.parent))
    cleanup_conversion_temp_files(file_path.parent)
    if result.returncode != 0:
        print(f"CAJ conversion failed: {file_path}\n{result.stderr}")
        write_conversion_failure(file_path, result.stderr)
        return None
    clear_conversion_failure(file_path)
    print(f"Converted: {pdf_path}")
    return pdf_path


def convert_caj_files(files: Iterable[Path], caj2pdf_exe: Path, mutool_exe: Path, retry_failed: bool = False) -> List[Path]:
    generated: List[Path] = []
    for file_path in files:
        pdf_path = convert_caj_file(file_path, caj2pdf_exe, mutool_exe, retry_failed=retry_failed)
        if pdf_path:
            generated.append(pdf_path)
    return generated


async def retry_saved_state_items(
    page,
    state_file: Path,
    state: Dict[str, object],
    query_dir: Path,
    file_type: str,
    retry_failed: bool,
    direct_concurrency: int,
    caj2pdf_exe: Path,
    mutool_exe: Path,
    retry_conversion_failed: bool,
) -> List[Path]:
    records_for_retry = retryable_state_records(state, retry_failed=retry_failed)
    items = [item for item in records_for_retry if item.get("status") != "failed"]
    skipped_failed = len(records_for_retry) - len(items)
    if skipped_failed:
        print(
            f"Skip {skipped_failed} saved failed items in direct-retry stage; "
            "they will be retried only after refreshing the result page."
        )
    if not items:
        return []

    print(f"Retrying {len(items)} saved interrupted/failed items directly without reopening result pages...")
    direct_results = await download_direct_batch(page, items, query_dir, file_type, direct_concurrency)
    recovered: List[Path] = []
    records = state_items(state)

    for item in items:
        key = str(item["key"])
        target = direct_results.get(key)
        if target and target.suffix.lower() == ".caj" and caj2pdf_exe.exists() and mutool_exe.exists():
            target = convert_caj_file(
                target,
                caj2pdf_exe,
                mutool_exe,
                retry_failed=retry_conversion_failed,
            ) or target

        if target:
            recovered.append(target)
            records.setdefault(key, {}).update({
                "status": "done",
                "file": str(target),
                "error": "",
                "updated_at": now_text(),
            })
            print(f"Recovered saved item: {target}")
        else:
            records.setdefault(key, {}).update({
                "status": "failed",
                "file": records.get(key, {}).get("file", ""),
                "error": "Saved href direct retry did not complete.",
                "updated_at": now_text(),
            })

    state["updated_at"] = now_text()
    write_json(state_file, state)
    return recovered


async def download_query(
    page,
    query: str,
    limit: int,
    file_type: str,
    query_dir: Path,
    retry_failed: bool,
    direct_concurrency: int,
    caj2pdf_exe: Path,
    mutool_exe: Path,
    retry_conversion_failed: bool,
    reopen_complete_queries: bool,
    assume_existing_states_complete: bool,
) -> List[Path]:
    query_dir.mkdir(parents=True, exist_ok=True)
    if caj2pdf_exe.exists() and mutool_exe.exists():
        convert_caj_files(query_dir.glob("*.caj"), caj2pdf_exe, mutool_exe, retry_failed=retry_conversion_failed)
    existing_pdfs = sorted(query_dir.glob("*.pdf"))
    existing_cajs = sorted(query_dir.glob("*.caj"))
    state_file = query_dir / "download_state.json"
    state = ensure_query_state(load_json(state_file, default_query_state(query, file_type)), query, file_type)
    if (
        assume_existing_states_complete
        and state_file.exists()
        and state_items(state)
        and state.get("query_status") in {"new", "running", None}
        and not state.get("completed_at")
    ):
        state["query_status"] = "complete"
        state["completed_at"] = now_text()
        state["updated_at"] = now_text()
        write_json(state_file, state)
        print(f"Marked existing query state as complete by option: {query}")

    was_complete_query = state.get("query_status") in {"complete", "limit_reached"}
    if is_query_complete(state, retry_failed=retry_failed):
        print(f"Query already complete, skip search and pagination: {query}")
        return done_files_from_state(state)
    if was_complete_query and not reopen_complete_queries:
        remaining = len(retryable_state_records(state, retry_failed=retry_failed))
        if remaining:
            print(
                f"Query was already complete; {remaining} saved items remain unresolved. "
                "Skip stale direct-link retries. Use --reopen-complete-queries to force a full page revisit."
            )
        return done_files_from_state(state)

    recovered = await retry_saved_state_items(
        page=page,
        state_file=state_file,
        state=state,
        query_dir=query_dir,
        file_type=file_type,
        retry_failed=retry_failed,
        direct_concurrency=direct_concurrency,
        caj2pdf_exe=caj2pdf_exe,
        mutool_exe=mutool_exe,
        retry_conversion_failed=retry_conversion_failed,
    )
    if recovered and is_query_complete(state, retry_failed=retry_failed):
        print(f"Query completed by saved direct retries, skip search and pagination: {query}")
        return done_files_from_state(state)

    state["query_status"] = "running"
    state["updated_at"] = now_text()
    write_json(state_file, state)

    await page.goto("https://kns.cnki.net/kns8s/defaultresult/index", wait_until="domcontentloaded", timeout=60000)
    await close_extra_pages(page.context, page)
    await ensure_not_verification(page)
    await fill_search_box(page, query)
    search_ready = await click_search(page)
    await close_extra_pages(page.context, page)
    await ensure_not_verification(page)
    await page.wait_for_timeout(3000)
    if not search_ready:
        await save_debug_snapshot(page, query_dir, "search_not_ready")
        state["query_status"] = "search_not_ready"
        state["updated_at"] = now_text()
        write_json(state_file, state)
        print(f"Search result page did not become ready for query '{query}'. Debug saved to {query_dir}.")
        return []

    resume_page = resume_start_page_from_state(state, retry_failed=retry_failed)
    if resume_page > 1:
        state["resume_target_page"] = resume_page
        state["updated_at"] = now_text()
        write_json(state_file, state)
        await goto_resume_result_page(page, resume_page)

    downloaded: List[Path] = []
    seen_pages = set()
    while True:
        await ensure_context_not_verification(page.context, page)
        page_info = await get_result_page_info(page)
        current_page = page_info["current"]
        total_pages = page_info["total_pages"]
        total_count = page_info["total_count"]
        state["last_seen_total_pages"] = total_pages
        state["total_count"] = total_count
        state["updated_at"] = now_text()
        write_json(state_file, state)
        if current_page in seen_pages:
            print(f"Stop pagination because page {current_page} was already processed.")
            state["query_status"] = "stopped_duplicate_page"
            state["updated_at"] = now_text()
            write_json(state_file, state)
            break
        seen_pages.add(current_page)

        remaining = 0 if limit == 0 else max(limit - len(downloaded), 0)
        if limit > 0 and remaining <= 0:
            break

        per_page_limit = 0 if limit == 0 else remaining
        print(f"Result page {current_page}/{total_pages}, total results: {total_count or 'unknown'}")
        items = await collect_download_items(page, file_type=file_type, limit=per_page_limit)
        if not items:
            screenshot = query_dir / f"no_download_links_page_{current_page}.png"
            html = query_dir / f"no_download_links_page_{current_page}.html"
            await page.screenshot(path=str(screenshot), full_page=True)
            html.write_text(await page.content(), encoding="utf-8", errors="ignore")
            print(f"No visible download links found for query '{query}' on page {current_page}. Debug saved to {query_dir}.")
            state["query_status"] = "no_download_links"
            state["updated_at"] = now_text()
            write_json(state_file, state)
            break

        pending_items: List[Dict[str, object]] = []
        for item in items:
            if limit > 0 and len(downloaded) >= limit:
                break
            key = str(item["key"])
            title = str(item["title"])
            index = int(item["index"])
            record = state["items"].get(key, {}) or find_state_record_by_title(state, title)
            existing_file = record.get("file")
            if record.get("status") == "done" and existing_file and Path(existing_file).exists():
                print(f"Resume skip done: {title}")
                state["items"][key] = {
                    **record,
                    "title": title,
                    "href": item.get("href") or record.get("href"),
                    "status": "done",
                    "file": existing_file,
                    "error": "",
                    "page": current_page,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                write_json(state_file, state)
                downloaded.append(Path(existing_file))
                continue
            matched_existing = find_existing_literature(title, existing_pdfs, existing_cajs)
            if matched_existing and matched_existing.suffix.lower() == ".caj" and caj2pdf_exe.exists() and mutool_exe.exists():
                matched_existing = convert_caj_file(
                    matched_existing,
                    caj2pdf_exe,
                    mutool_exe,
                    retry_failed=retry_conversion_failed,
                ) or matched_existing
            if matched_existing:
                state["items"][key] = {
                    **record,
                    "title": title,
                    "href": item.get("href"),
                    "status": "done",
                    "file": str(matched_existing),
                    "error": "",
                    "page": current_page,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                write_json(state_file, state)
                print(f"Resume matched existing file: {title}")
                downloaded.append(matched_existing)
                continue
            if record.get("status") == "failed" and not retry_failed:
                print(f"Resume skip failed: {title}")
                continue

            state["items"][key] = {
                **record,
                "title": title,
                "href": item.get("href"),
                "status": "pending",
                "page": current_page,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            write_json(state_file, state)
            pending_items.append(item)

        direct_results: Dict[str, Optional[Path]] = {}
        if pending_items and direct_concurrency > 1:
            print(f"Direct batch downloading {len(pending_items)} items with concurrency={direct_concurrency}...")
            direct_results = await download_direct_batch(page, pending_items, query_dir, file_type, direct_concurrency)

        for item in pending_items:
            await ensure_context_not_verification(page.context, page)
            if limit > 0 and len(downloaded) >= limit:
                break
            key = str(item["key"])
            title = str(item["title"])
            index = int(item["index"])

            target = direct_results.get(key)
            if target is None and direct_concurrency <= 1:
                target = await download_item_direct(page, item, query_dir, file_type)
            if target is None:
                target = await try_download_link(page, item["locator"], query_dir, file_type, index, title=title)
            if target:
                if target.suffix.lower() == ".caj" and caj2pdf_exe.exists() and mutool_exe.exists():
                    target = convert_caj_file(
                        target,
                        caj2pdf_exe,
                        mutool_exe,
                        retry_failed=retry_conversion_failed,
                    ) or target
                downloaded.append(target)
                state["items"][key].update({
                    "status": "done",
                    "file": str(target),
                    "error": "",
                    "page": current_page,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
                print(f"Downloaded: {target}")
            else:
                state["items"][key].update({
                    "status": "failed",
                    "file": "",
                    "error": "Download did not complete.",
                    "page": current_page,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
            state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            write_json(state_file, state)

        state["last_completed_page"] = max(int(state.get("last_completed_page") or 0), current_page)
        state["query_status"] = "running"
        state["updated_at"] = now_text()
        write_json(state_file, state)

        if limit > 0 and len(downloaded) >= limit:
            state["query_status"] = "limit_reached"
            state["completed_at"] = now_text()
            state["updated_at"] = now_text()
            write_json(state_file, state)
            break
        if not await goto_next_result_page(page):
            latest_page_info = await get_result_page_info(page)
            if latest_page_info.get("total_pages", 1) > latest_page_info.get("current", 1):
                state["query_status"] = "pagination_blocked"
                state["completed_at"] = None
            else:
                state["query_status"] = "complete"
                state["completed_at"] = now_text()
            state["updated_at"] = now_text()
            write_json(state_file, state)
            break

    return downloaded


def copy_pdfs_to_knowledge_base(run_dir: Path, target_dir: Path, force: bool) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for pdf in run_dir.rglob("*.pdf"):
        query_name = pdf.parent.name
        safe_name = sanitize_filename(f"{query_name}__{pdf.name}")
        target = target_dir / safe_name
        if target.exists() and not force:
            print(f"Skip existing: {target}")
            continue
        shutil.copy2(pdf, target)
        print(f"Copied to knowledge base: {target}")


async def run(args) -> int:
    from playwright.async_api import async_playwright

    global VERIFICATION_POLL_SECONDS, VERIFICATION_COOLDOWN_SECONDS, VERIFICATION_MAX_WAIT_SECONDS
    args.limit = normalize_limit(args.limit, default=5, maximum=0, label="limit")
    args.max_queries = normalize_limit(args.max_queries, default=0, maximum=0, label="max_queries")
    requested_direct_concurrency = normalize_limit(
        args.direct_concurrency,
        default=1,
        maximum=5,
        label="direct_concurrency",
    )
    if requested_direct_concurrency != 1:
        print(
            f"Direct download concurrency {requested_direct_concurrency} is disabled "
            "for manual-verification mode; using 1."
        )
    args.direct_concurrency = 1
    VERIFICATION_POLL_SECONDS = max(1, args.verification_poll_seconds)
    VERIFICATION_COOLDOWN_SECONDS = max(0, args.verification_cooldown_seconds)
    VERIFICATION_MAX_WAIT_SECONDS = max(30, args.verification_max_wait_seconds)

    caj2pdf_exe = Path(args.caj2pdf_exe)
    mutool_exe = Path(args.mutool_exe)
    if args.file_type.lower() == "caj":
        if not caj2pdf_exe.exists() or not mutool_exe.exists():
            raise FileNotFoundError("CAJ conversion requires caj2pdf.exe and mutool.exe.")

    selected_jobs = [name.strip() for name in args.jobs.split(",") if name.strip()]
    for name in selected_jobs:
        if name not in JOBS:
            raise ValueError(f"Unknown job: {name}. Choose from: {', '.join(JOBS)}")

    for job_name in selected_jobs:
        job = JOBS[job_name]
        run_dir = RUN_ROOT / job_name.lower()
        target_dir = Path(job["target_dir"])
        if caj2pdf_exe.exists() and mutool_exe.exists():
            convert_caj_files(
                run_dir.rglob("*.caj"),
                caj2pdf_exe,
                mutool_exe,
                retry_failed=args.retry_conversion_failed,
            )
        copy_pdfs_to_knowledge_base(run_dir, target_dir, force=args.force)

    async with async_playwright() as p:
        launch_options = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": False,
            "accept_downloads": True,
            "downloads_path": str(RUN_ROOT / "_downloads"),
            "viewport": {"width": 1400, "height": 900},
        }
        if args.no_proxy:
            launch_options["env"] = build_browser_env(no_proxy=True)
            launch_options["args"] = ["--no-proxy-server", "--proxy-server=direct://", "--proxy-bypass-list=*"]
            print("CNKI browser proxy mode: direct connection; system HTTP/SOCKS proxy is ignored for this browser.")
        context = await p.chromium.launch_persistent_context(**launch_options)
        page = context.pages[0] if context.pages else await context.new_page()
        await close_extra_pages(context, page)
        await page.goto("https://kns.cnki.net/", wait_until="domcontentloaded", timeout=60000)

        await wait_for_user(
            "\nIn the browser, log in to CNKI and complete any verification. Then press Enter here to start batch retrieval. During retrieval, suspected verification pages will pause the script; inspect/solve them in the browser, then press Enter here to continue..."
        )
        page = await get_main_page(context, page)
        await close_extra_pages(context, page)
        if args.login_only:
            print("Login-only mode finished. The CNKI browser profile has been saved.")
            await context.close()
            return 0

        for job_name in selected_jobs:
            job = JOBS[job_name]
            query_file = Path(job["query_file"])
            target_dir = Path(job["target_dir"])
            run_dir = RUN_ROOT / job_name.lower()
            queries = parse_queries(query_file)
            if args.max_queries:
                queries = queries[: args.max_queries]

            print(f"\n=== Browser retrieval for {job_name}: {len(queries)} queries ===")
            for item in queries:
                query = item["query"]
                query_dir = run_dir / sanitize_filename(query)
                print(f"\nQuery: {query}")
                try:
                    downloaded = await download_query(
                        page=page,
                        query=query,
                        limit=args.limit,
                        file_type=args.file_type,
                        query_dir=query_dir,
                        retry_failed=args.retry_failed,
                        direct_concurrency=args.direct_concurrency,
                        caj2pdf_exe=caj2pdf_exe,
                        mutool_exe=mutool_exe,
                        retry_conversion_failed=args.retry_conversion_failed,
                        reopen_complete_queries=args.reopen_complete_queries,
                        assume_existing_states_complete=args.assume_existing_states_complete,
                    )
                    convert_caj_files(
                        downloaded,
                        caj2pdf_exe,
                        mutool_exe,
                        retry_failed=args.retry_conversion_failed,
                    )
                except Exception as exc:
                    print(f"Query failed, continue next query: {query}\nReason: {exc}")
                finally:
                    page = await get_main_page(context, page)
                    await close_extra_pages(context, page)

            copy_pdfs_to_knowledge_base(run_dir, target_dir, force=args.force)

        await context.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Semi-automatic CNKI browser retrieval for multi-agent KG corpora.")
    parser.add_argument("--jobs", default="Gov,Market,Citizen", help="Comma-separated jobs: Gov,Market,Citizen")
    parser.add_argument("--limit", type=int, default=0, help="Downloads per query. 0 means all result pages.")
    parser.add_argument("--max-queries", type=int, default=0, help="Only run the first N queries in each job. 0 means all queries.")
    parser.add_argument("--file-type", choices=["pdf", "caj"], default="pdf", help="Prefer PDF downloads or CAJ downloads.")
    parser.add_argument("--caj2pdf-exe", default=str(DEFAULT_CAJ2PDF_EXE))
    parser.add_argument("--mutool-exe", default=str(DEFAULT_MUTOOL_EXE))
    parser.add_argument("--force", action="store_true", help="Overwrite PDFs in knowledge folders.")
    parser.add_argument("--direct-concurrency", type=int, default=3, help="Concurrent direct PDF requests per result page. Keep low to reduce CNKI verification risk.")
    parser.add_argument("--verification-poll-seconds", type=int, default=5, help="Seconds between checks while waiting for manual CNKI slider verification.")
    parser.add_argument("--verification-cooldown-seconds", type=int, default=20, help="Seconds to wait after manual verification before continuing requests.")
    parser.add_argument("--verification-max-wait-seconds", type=int, default=600, help="Maximum seconds to wait on a detected verification page before continuing.")
    parser.add_argument("--retry-conversion-failed", action="store_true", help="Retry CAJ files that previously failed conversion.")
    parser.add_argument("--reopen-complete-queries", action="store_true", help="Reopen completed query result pages when saved direct retries still fail.")
    parser.add_argument("--assume-existing-states-complete", action="store_true", help="One-time migration option: treat old download_state.json files without query_status as completed queries.")
    parser.add_argument("--login-only", action="store_true", help="Open the persistent CNKI browser profile for manual login, then exit without retrieval.")
    parser.add_argument("--no-proxy", action="store_true", help="Launch the CNKI browser with direct connection, ignoring process HTTP/SOCKS proxy variables.")
    parser.add_argument("--retry-failed", dest="retry_failed", action="store_true", default=True, help="Retry failed or interrupted download items.")
    parser.add_argument("--no-retry-failed", dest="retry_failed", action="store_false", help="Skip previously failed download items.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
