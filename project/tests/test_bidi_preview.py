import os
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "project" / "ui" / "static"


def _browser_executable():
    configured = os.environ.get("DOCUSYNC_BROWSER_PATH")
    candidates = [Path(configured)] if configured else []
    candidates.extend([
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ])
    return next((path for path in candidates if path.is_file()), None)


def test_real_browser_renders_bidi_isolation_tables_lists_and_heading(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    executable = _browser_executable()
    if executable is None:
        pytest.skip("A local Chromium, Edge or Chrome browser is not installed.")

    fixture = """<!doctype html><html lang="en"><head><meta charset="utf-8">
      <link rel="stylesheet" href="/workspace.css"><style>
      :root{--line:#cbd2ce;--paper:#fff;--mute:#56645d;--mono:monospace;--ink:#18251e}
      body{font:18px Arial,sans-serif;margin:20px;color:var(--ink)}.textview{max-width:800px}
      .tb{margin:0 0 12px}.tb table{table-layout:fixed}.tb td,.tb th{width:50%}
      </style></head><body><main id="preview"></main>
      <script src="/bidi-preview.js"></script><script>
      window.previewBlocks=[
        {tag:"h2",kind:"heading",text:"نتائج API 42",language:{base_direction:"rtl",language:"ar"},cells:[],children:[]},
        {tag:"p",kind:"body",text:"هذا فحص API 42 بتاريخ 2026-12-05 بمبلغ $50 ورابط https://example.test والقيمة ١٢٣ ومعادلة Δx² ≤ ½.",language:{base_direction:"rtl",language:"ar",direction:"mixed"},cells:[],children:[]},
        {tag:"ol",kind:"list",text:"",language:{base_direction:"rtl",language:"ar"},cells:[],children:[
          {text:"راجع رقم 42 و API.",language:{base_direction:"rtl"}},
          {text:"النتيجة ١٢٣.",language:{base_direction:"rtl"}}]},
        {tag:"table",kind:"table",source:"native",caption:"الجدول 1 — API results",language:{base_direction:"rtl",language:"ar"},children:[],
          cells:[
            {row:0,col:0,text:"API 42",header:true,rowspan:1,colspan:1,language:{base_direction:"ltr"}},
            {row:0,col:1,text:"الرمز",header:true,rowspan:1,colspan:1,language:{base_direction:"rtl"}},
            {row:1,col:0,text:"12.5",header:false,rowspan:1,colspan:1,language:{base_direction:"ltr"}},
            {row:1,col:1,text:"القيمة ١٢٣",header:false,rowspan:1,colspan:1,language:{base_direction:"rtl"}},
            {row:2,col:0,text:"",header:false,rowspan:1,colspan:1,language:{base_direction:"ltr"}},
            {row:2,col:1,text:"الإجمالي",header:false,rowspan:1,colspan:1,language:{base_direction:"rtl"}}
          ]}
      ];
      window.paint=()=>{document.querySelector('#preview').innerHTML=window.DocuSyncBidi.renderTextBlocks(
        window.previewBlocks,false,{languageLabel:()=>'',blockOrder:b=>b.reading_order||1});};
      window.paint();</script></body></html>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/workspace.css"):
                path, mime = STATIC / "workspace.css", "text/css; charset=utf-8"
            elif self.path.startswith("/bidi-preview.js"):
                path, mime = STATIC / "bidi-preview.js", "text/javascript; charset=utf-8"
            else:
                body = fixture.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    browser = None
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=str(executable), headless=True)
            page = browser.new_page(viewport={"width": 1150, "height": 880}, device_scale_factor=1)
            page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="networkidle")
            page.wait_for_selector(".textview")
            actual_ir = os.environ.get("DOCUSYNC_C15_IR_JSON")
            if actual_ir:
                document = json.loads(Path(actual_ir).read_text(encoding="utf-8"))
                blocks = document["pages"][0]["blocks"]
                page.evaluate("blocks => { window.previewBlocks=blocks; window.paint(); }", blocks)
                expected = []
                for block in blocks:
                    content = block.get("text") or block.get("caption") or block.get("alt") or ""
                    if block.get("tag") != "table" and content:
                        expected.append(content)
                    for child in block.get("children", []):
                        expected.append(child.get("text", ""))
                    cells = block.get("cells", [])
                    if cells:
                        if block.get("caption"):
                            expected.append(block["caption"])
                        rtl = block.get("language", {}).get("base_direction") == "rtl"
                        cells = sorted(cells, key=lambda item: (item["row"], -item["col"] if rtl and
                                                               block.get("source") == "native" else item["col"]))
                        expected.extend(cell.get("text", "") for cell in cells)
                actual = page.locator(".tb bdi").evaluate_all("nodes => nodes.map(node => node.textContent)")
                assert actual == expected
                assert page.locator('.tb [dir="rtl"]').count() >= 1
            else:
                table = page.locator("table")
                assert table.get_attribute("dir") == "rtl"
                assert page.locator("h2").count() == 1
                assert page.locator("ol li").count() == 2
                assert page.locator(".tb bdi").count() >= 10
                cells = page.locator("table tr:first-child th")
                assert [cells.nth(i).inner_text() for i in range(cells.count())] == ["الرمز", "API 42"]
                rtl_box = cells.nth(0).bounding_box()
                ltr_box = cells.nth(1).bounding_box()
                assert rtl_box["x"] > ltr_box["x"]
                assert page.locator(".tb bdi").first.evaluate("e => getComputedStyle(e).unicodeBidi") == "isolate"
                expected = page.evaluate("previewBlocks[1].text")
                assert page.locator(".tb").nth(1).inner_text().endswith(expected)

            screenshot = os.environ.get("DOCUSYNC_C15_SCREENSHOT")
            if screenshot:
                Path(screenshot).parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=screenshot, full_page=True)

            baseline = os.environ.get("DOCUSYNC_C15_BEFORE_SCREENSHOT")
            if baseline:
                Path(baseline).parent.mkdir(parents=True, exist_ok=True)
                page.evaluate("""() => {
                  const blocks=previewBlocks; const esc=s=>String(s||'').replace(/[&<>\"']/g,c=>
                    ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));
                  document.querySelector('#preview').innerHTML=blocks.map(b=>{
                    let d='<div>'+esc(b.text||b.caption||'')+'</div>';
                    if(b.cells?.length){const rows=new Map();const rtl=b.language?.base_direction==='rtl';
                      const cells=rtl&&b.source==='native'?[...b.cells].sort((a,z)=>a.row-z.row||z.col-a.col):b.cells;
                      for(const cell of cells){if(!rows.has(cell.row))rows.set(cell.row,[]);const tag=cell.header?'th':'td';
                        rows.get(cell.row).push('<'+tag+'>'+esc(cell.text)+'</'+tag+'>')}
                      d+='<table>'+[...rows.values()].map(row=>'<tr>'+row.join('')+'</tr>').join('')+'</table>'}
                    return '<article><small>'+b.tag+'</small>'+d+'</article>'}).join('');
                }""")
                page.screenshot(path=baseline, full_page=True)
    finally:
        server.shutdown()
        server.server_close()
