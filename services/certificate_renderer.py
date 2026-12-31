import base64
import html
import io
import re
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
import httpx
from PIL import Image

REQUIRED_PLACEHOLDERS = ["student_name", "course_name", "credential_id"]

ALL_PLACEHOLDERS = [
    {"key": "student_name", "required": True, "desc": "Full name of the learner"},
    {"key": "course_name", "required": True, "desc": "Title of the completed course"},
    {"key": "credential_id", "required": True, "desc": "Unique verification ID (e.g. NU-A1B2C3D4)"},
    {"key": "org_name", "required": False, "desc": "Issuing organisation name"},
    {"key": "org_logo_url", "required": False, "desc": "URL to the issuing organisation logo"},
    {"key": "completion_date", "required": False, "desc": "Formatted completion date (e.g. December 31, 2026)"},
    {"key": "verify_url", "required": False, "desc": "Public verification link (https://learn.nu-age.com.ng/verify/...)"},
    {"key": "qr_code_data_url", "required": False, "desc": "Data URI of the verification QR code PNG"},
    {"key": "signatory_name", "required": False, "desc": "Primary signatory full name"},
    {"key": "signatory_title", "required": False, "desc": "Primary signatory title/role"},
    {"key": "signature_url", "required": False, "desc": "Uploaded signature image URL"},
    {"key": "signatory2_name", "required": False, "desc": "Optional second signatory name"},
    {"key": "signatory2_title", "required": False, "desc": "Optional second signatory title"},
    {"key": "signature2_url", "required": False, "desc": "Optional second signature image URL"},
    {"key": "background_image_url", "required": False, "desc": "Optional background/border image URL"},
    {"key": "primary_color", "required": False, "desc": "Primary brand hex color"},
    {"key": "accent_color", "required": False, "desc": "Accent hex color"},
    {"key": "subtitle", "required": False, "desc": "Certificate heading/subtitle"},
]

ALLOWED_IMAGE_HOSTS = (
    "nu-age-cdn.b-cdn.net",
    "learn.nu-age.com.ng",
    "api.nu-age.name.ng",
    "nu-age.com.ng",
    "nu-age.name.ng",
)


def build_qr_data_url(url: str) -> str:
    try:
        import segno
        qr = segno.make(url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="png", scale=4, border=1, dark="#035800", light="#FFFFFF")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception:
        return ""


def _safe_hex(val: Optional[str], fallback: str) -> str:
    if not val:
        return fallback
    s = str(val).strip()
    if re.match(r"^#[0-9a-fA-F]{3,8}$", s):
        return s
    return fallback


def sanitize_certificate_html(raw_html: str) -> str:
    """
    Strips active script/iframe/event-handler vectors so org-uploaded HTML templates
    cannot execute scripts or trigger SSRF when rendered on the server or previewed.
    """
    cleaned = raw_html or ""
    # Remove dangerous tags completely
    cleaned = re.sub(
        r"<\s*(script|iframe|object|embed|form|meta|link|base)[^>]*>.*?<\s*/\s*\1\s*>",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"<\s*(script|iframe|object|embed|meta|link|base)[^>]*\/?\s*>",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Strip inline JS event handlers (onclick=, onload=, etc.)
    cleaned = re.sub(
        r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Neutralize javascript: URIs
    cleaned = re.sub(r"javascript\s*:", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def validate_custom_html(raw_html: str) -> Dict[str, Any]:
    text = (raw_html or "").strip()
    if not text:
        return {
            "valid": False,
            "missing_required": list(REQUIRED_PLACEHOLDERS),
            "detected_placeholders": [],
            "warnings": ["HTML template is empty."],
        }

    detected = sorted(set(re.findall(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", text)))
    missing = [req for req in REQUIRED_PLACEHOLDERS if req not in detected]
    warnings: List[str] = []

    if re.search(r"<\s*(script|iframe|object|embed)", text, re.IGNORECASE):
        warnings.append("Scripts, iframes, and embeds are automatically stripped for security.")
    if "qr_code_data_url" not in detected and "verify_url" not in detected:
        warnings.append("Consider including {{qr_code_data_url}} or {{verify_url}} for instant credential verification.")

    return {
        "valid": len(missing) == 0,
        "missing_required": missing,
        "detected_placeholders": detected,
        "warnings": warnings,
    }


def _signature_block_html(name: str, title: str, sig_url: str, text_color: str, muted_color: str, border_color: str) -> str:
    if not name and not title and not sig_url:
        return ""
    sig_img = (
        f'<img src="{html.escape(sig_url, quote=True)}" alt="Signature" style="max-height:46px;max-width:160px;object-fit:contain;margin:0 auto 4px auto;display:block;" />'
        if sig_url
        else '<div style="height:34px;"></div>'
    )
    return f"""
    <div style="text-align:center;min-width:170px;">
      {sig_img}
      <div style="border-top:1.5px solid {border_color};padding-top:6px;">
        <div style="font-size:13px;font-weight:700;color:{text_color};">{html.escape(name)}</div>
        <div style="font-size:10px;color:{muted_color};margin-top:2px;">{html.escape(title)}</div>
      </div>
    </div>
    """


def _render_preset_html(preset_id: str, ctx: Dict[str, str]) -> str:
    primary = _safe_hex(ctx.get("primary_color"), "#035800")
    accent = _safe_hex(ctx.get("accent_color"), "#F59E0B")
    bg_url = ctx.get("background_image_url", "")
    logo_url = ctx.get("org_logo_url", "")
    qr_url = ctx.get("qr_code_data_url", "")
    subtitle = html.escape(ctx.get("subtitle") or "Certificate of Completion")
    student = html.escape(ctx.get("student_name") or "Nu Age Learner")
    course = html.escape(ctx.get("course_name") or "Course Title")
    org_name = html.escape(ctx.get("org_name") or "Nu Age")
    comp_date = html.escape(ctx.get("completion_date") or "")
    cred_id = html.escape(ctx.get("credential_id") or "")
    verify_url = html.escape(ctx.get("verify_url") or "")

    bg_style = (
        f"background-image:url('{html.escape(bg_url, quote=True)}');background-size:cover;background-position:center;"
        if bg_url
        else ""
    )

    is_dark = preset_id == "executive"
    text_col = "#F8FAFC" if is_dark else "#111827"
    muted_col = "#CBD5E1" if is_dark else "#64748B"
    line_col = "rgba(255,255,255,0.28)" if is_dark else "rgba(15,23,42,0.22)"

    sig1 = _signature_block_html(
        ctx.get("signatory_name", ""),
        ctx.get("signatory_title", ""),
        ctx.get("signature_url", ""),
        text_col,
        muted_col,
        line_col,
    )
    sig2 = _signature_block_html(
        ctx.get("signatory2_name", ""),
        ctx.get("signatory2_title", ""),
        ctx.get("signature2_url", ""),
        text_col,
        muted_col,
        line_col,
    )
    date_block = f"""
    <div style="text-align:center;min-width:140px;">
      <div style="height:34px;display:flex;align-items:flex-end;justify-content:center;font-size:13px;font-weight:700;color:{text_col};padding-bottom:6px;">{comp_date}</div>
      <div style="border-top:1.5px solid {line_col};padding-top:6px;">
        <div style="font-size:10px;text-transform:uppercase;letter-spacing:1.2px;color:{muted_col};font-weight:600;">Date Issued</div>
      </div>
    </div>
    """

    logo_block = (
        f'<img src="{html.escape(logo_url, quote=True)}" alt="{org_name}" style="height:54px;max-width:180px;object-fit:contain;" />'
        if logo_url
        else f'<div style="display:inline-block;padding:8px 16px;border-radius:10px;background:{primary};color:#fff;font-weight:800;font-size:15px;letter-spacing:0.6px;">{org_name}</div>'
    )

    qr_block = (
        f'<div style="text-align:right;"><img src="{qr_url}" alt="Verify QR" style="width:66px;height:66px;border-radius:6px;border:1px solid {line_col};padding:3px;background:#fff;" /><div style="font-size:8.5px;color:{muted_col};margin-top:3px;font-family:monospace;">{cred_id}</div></div>'
        if qr_url
        else f'<div style="font-size:10px;color:{muted_col};font-family:monospace;">ID: {cred_id}</div>'
    )

    if preset_id == "modern":
        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8" /><style>
@page {{ size: A4 landscape; margin: 0; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ width: 297mm; height: 210mm; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #FFFFFF; color: {text_col}; {bg_style} }}
</style></head>
<body>
  <div style="display:flex;width:100%;height:100%;">
    <div style="width:26mm;height:100%;background:linear-gradient(180deg, {primary}, {accent});"></div>
    <div style="flex:1;padding:18mm 20mm;display:flex;flex-direction:column;justify-content:space-between;background:rgba(255,255,255,0.92);">
      <div style="display:flex;align-items:center;justify-content:space-between;">
        <div style="display:flex;align-items:center;gap:14px;">
          {logo_block}
          <div style="font-size:14px;font-weight:800;color:{primary};letter-spacing:0.4px;">{org_name}</div>
        </div>
        <div style="font-size:11px;font-weight:800;text-transform:uppercase;letter-spacing:2px;color:{primary};padding:6px 14px;border-radius:999px;background:rgba(3,88,0,0.08);">{subtitle}</div>
      </div>

      <div style="margin:10mm 0;">
        <div style="font-size:13px;text-transform:uppercase;letter-spacing:2px;color:{muted_col};font-weight:700;">This certifies that</div>
        <div style="font-size:42px;font-weight:900;color:{text_col};margin-top:8px;line-height:1.12;">{student}</div>
        <div style="width:72px;height:4px;background:{accent};border-radius:2px;margin:14px 0;"></div>
        <div style="font-size:14px;color:{muted_col};">has successfully completed all requirements for</div>
        <div style="font-size:24px;font-weight:800;color:{primary};margin-top:6px;">{course}</div>
      </div>

      <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:20px;">
        <div style="display:flex;align-items:flex-end;gap:28px;">
          {date_block}
          {sig1}
          {sig2}
        </div>
        {qr_block}
      </div>
    </div>
  </div>
</body></html>"""

    if preset_id == "executive":
        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8" /><style>
@page {{ size: A4 landscape; margin: 0; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ width: 297mm; height: 210mm; font-family: Georgia, 'Times New Roman', serif; background: #0B1410; color: {text_col}; {bg_style} }}
</style></head>
<body>
  <div style="width:100%;height:100%;padding:12mm;background:rgba(11,20,16,0.92);">
    <div style="width:100%;height:100%;border:2px solid {accent};padding:4mm;">
      <div style="width:100%;height:100%;border:1px solid rgba(255,255,255,0.22);padding:14mm 18mm;display:flex;flex-direction:column;justify-content:space-between;text-align:center;">
        <div style="display:flex;align-items:center;justify-content:space-between;">
          <div style="text-align:left;">{logo_block}</div>
          <div style="font-family:sans-serif;font-size:11px;font-weight:700;letter-spacing:2.5px;text-transform:uppercase;color:{accent};">{org_name}</div>
        </div>

        <div>
          <div style="font-family:sans-serif;font-size:12px;letter-spacing:3.5px;text-transform:uppercase;color:{accent};font-weight:700;">{subtitle}</div>
          <div style="font-size:44px;font-weight:700;color:#FFFFFF;margin-top:12px;">{student}</div>
          <div style="font-family:sans-serif;font-size:13px;color:{muted_col};margin-top:12px;">has demonstrated mastery and successfully completed</div>
          <div style="font-size:24px;font-weight:700;color:#86EFAC;margin-top:8px;">{course}</div>
        </div>

        <div style="display:flex;align-items:flex-end;justify-content:space-between;text-align:left;font-family:sans-serif;">
          {date_block}
          {sig1}
          {sig2}
          {qr_block}
        </div>
      </div>
    </div>
  </div>
</body></html>"""

    if preset_id == "minimal":
        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8" /><style>
@page {{ size: A4 landscape; margin: 0; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ width: 297mm; height: 210mm; font-family: -apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', sans-serif; background: #FAFAFA; color: {text_col}; {bg_style} }}
</style></head>
<body>
  <div style="width:100%;height:100%;padding:18mm 22mm;display:flex;flex-direction:column;justify-content:space-between;background:rgba(250,250,250,0.94);">
    <div style="display:flex;align-items:center;justify-content:space-between;border-bottom:1.5px solid {line_col};padding-bottom:12px;">
      <div style="display:flex;align-items:center;gap:12px;">
        {logo_block}
        <span style="font-size:15px;font-weight:800;color:{text_col};">{org_name}</span>
      </div>
      <span style="font-size:11px;font-weight:700;letter-spacing:1.6px;text-transform:uppercase;color:{primary};">{subtitle}</span>
    </div>

    <div style="padding:8mm 0;">
      <div style="font-size:12px;color:{muted_col};font-weight:600;">AWARDED TO</div>
      <div style="font-size:44px;font-weight:900;letter-spacing:-0.8px;color:{text_col};margin-top:6px;">{student}</div>
      <div style="font-size:14px;color:{muted_col};margin-top:16px;">For completing the course</div>
      <div style="font-size:26px;font-weight:800;color:{primary};margin-top:4px;">{course}</div>
      <div style="font-size:10.5px;color:{muted_col};margin-top:14px;font-family:monospace;">Verify: {verify_url}</div>
    </div>

    <div style="display:flex;align-items:flex-end;justify-content:space-between;border-top:1.5px solid {line_col};padding-top:14px;">
      <div style="display:flex;align-items:flex-end;gap:32px;">
        {date_block}
        {sig1}
        {sig2}
      </div>
      {qr_block}
    </div>
  </div>
</body></html>"""

    # Default preset: "classic" (Classic Academic)
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8" /><style>
@page {{ size: A4 landscape; margin: 0; }}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ width: 297mm; height: 210mm; font-family: Georgia, 'Times New Roman', serif; background: #FFFDF7; color: {text_col}; {bg_style} }}
</style></head>
<body>
  <div style="width:100%;height:100%;padding:10mm;background:rgba(255,253,247,0.92);">
    <div style="width:100%;height:100%;border:4px solid {primary};padding:3.5mm;">
      <div style="width:100%;height:100%;border:1.5px solid {accent};padding:12mm 16mm;display:flex;flex-direction:column;justify-content:space-between;text-align:center;">
        <div style="display:flex;flex-direction:column;align-items:center;gap:6px;">
          {logo_block}
          <div style="font-family:sans-serif;font-size:12px;font-weight:800;letter-spacing:3px;text-transform:uppercase;color:{primary};margin-top:4px;">{subtitle}</div>
        </div>

        <div>
          <div style="font-size:14px;font-style:italic;color:{muted_col};">This is proudly presented to</div>
          <div style="font-size:44px;font-weight:700;color:{text_col};margin:10px 0 8px 0;">{student}</div>
          <div style="font-size:14px;color:{muted_col};">for successfully completing the course</div>
          <div style="font-size:24px;font-weight:700;color:{primary};margin-top:6px;">{course}</div>
          <div style="font-family:sans-serif;font-size:12px;color:{muted_col};margin-top:6px;">Offered by <strong>{org_name}</strong></div>
        </div>

        <div style="display:flex;align-items:flex-end;justify-content:space-between;font-family:sans-serif;padding-top:8px;">
          {date_block}
          {sig1}
          {sig2}
          {qr_block}
        </div>
      </div>
    </div>
  </div>
</body></html>"""


def render_certificate_html(config: Dict[str, Any], context: Dict[str, str]) -> str:
    mode = str(config.get("mode") or "preset").lower()
    merged = {
        **context,
        "primary_color": _safe_hex(config.get("primary_color") or context.get("primary_color"), "#035800"),
        "accent_color": _safe_hex(config.get("accent_color") or context.get("accent_color"), "#F59E0B"),
        "subtitle": str(config.get("subtitle") or "Certificate of Completion"),
        "org_logo_url": str(config.get("org_logo_url") or context.get("org_logo_url") or ""),
        "background_image_url": str(config.get("background_image_url") or ""),
        "signatory_name": str(config.get("signatory_name") or ""),
        "signatory_title": str(config.get("signatory_title") or ""),
        "signature_url": str(config.get("signature_url") or ""),
        "signatory2_name": str(config.get("signatory2_name") or ""),
        "signatory2_title": str(config.get("signatory2_title") or ""),
        "signature2_url": str(config.get("signature2_url") or ""),
    }

    if mode == "custom_html" and str(config.get("custom_html") or "").strip():
        safe_tpl = sanitize_certificate_html(str(config["custom_html"]))

        def _replace(match: re.Match) -> str:
            key = match.group(1).strip()
            val = str(merged.get(key, ""))
            # URLs / data URIs should be attribute-safe, text HTML-escaped
            return html.escape(val, quote=True)

        return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", _replace, safe_tpl)

    preset_id = str(config.get("preset_id") or "classic").lower()
    return _render_preset_html(preset_id, merged)


def _fetch_image_as_png_data_uri(url: str) -> str:
    """
    Fetches an external image URL (Bunny CDN, org logo, signature PNG/WebP/JPG)
    and converts it to an inline PNG data URI so BOTH WeasyPrint and PyMuPDF
    embed the actual pixels cleanly with zero '[image]' placeholders.
    """
    clean = (url or "").strip()
    if not clean:
        return ""
    if clean.startswith("data:image/"):
        return clean
    if not (clean.startswith("http://") or clean.startswith("https://")):
        return ""
    try:
        resp = httpx.get(clean, timeout=12.0, follow_redirects=True)
        if resp.status_code != 200 or not resp.content:
            return ""
        content_type = (resp.headers.get("content-type") or "").lower()
        if "svg" in content_type or clean.lower().endswith(".svg"):
            b64 = base64.b64encode(resp.content).decode("ascii")
            return f"data:image/svg+xml;base64,{b64}"
        img = Image.open(io.BytesIO(resp.content))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA")
        out = io.BytesIO()
        img.save(out, format="PNG")
        b64 = base64.b64encode(out.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception as ex:
        print(f"[CERTIFICATE] Could not inline image {clean}: {ex}")
        return ""


def inline_remote_images_in_html(html_str: str) -> str:
    """Replaces all http(s) <img src="..."> and CSS url(...) references with inline base64 data URIs."""
    cache: Dict[str, str] = {}

    def _resolve(u: str) -> str:
        u = html.unescape(u.strip())
        if u not in cache:
            cache[u] = _fetch_image_as_png_data_uri(u)
        return cache[u]

    def _img_sub(m: re.Match) -> str:
        prefix, quote, url, suffix = m.group(1), m.group(2), m.group(3), m.group(4)
        inlined = _resolve(url)
        if not inlined:
            return f"{prefix}{quote}{quote}{suffix}"
        return f"{prefix}{quote}{inlined}{quote}{suffix}"

    out = re.sub(
        r'(<img\b[^>]*?\bsrc\s*=\s*)(["\'])(https?://[^"\']+)\2([^>]*>)',
        _img_sub,
        html_str,
        flags=re.IGNORECASE,
    )

    def _css_url_sub(m: re.Match) -> str:
        url = m.group(1).strip().strip('"').strip("'")
        if not (url.startswith("http://") or url.startswith("https://")):
            return m.group(0)
        inlined = _resolve(url)
        return f"url('{inlined}')" if inlined else "none"

    out = re.sub(r"url\(\s*([^)]+)\s*\)", _css_url_sub, out, flags=re.IGNORECASE)
    return out


def render_html_to_pdf_bytes(html_str: str) -> bytes:
    """
    Renders A4-landscape HTML into vector PDF bytes via WeasyPrint,
    inlining all remote images first so logos & signatures ALWAYS render,
    with an automatic PyMuPDF Story fallback if native WeasyPrint libs are absent.
    """
    inlined_html = inline_remote_images_in_html(html_str)
    try:
        from weasyprint import HTML
        return HTML(string=inlined_html).write_pdf()
    except Exception as wp_err:
        print(f"[CERTIFICATE] WeasyPrint unavailable/failed ({wp_err}); using PyMuPDF Story fallback.")
        # Normalize fixed mm widths for PyMuPDF Story so nothing clips off the right edge
        fallback_html = re.sub(r"width\s*:\s*297mm\s*;?", "width: 100%;", inlined_html, flags=re.IGNORECASE)
        fallback_html = re.sub(r"height\s*:\s*210mm\s*;?", "", fallback_html, flags=re.IGNORECASE)
        buf = io.BytesIO()
        writer = fitz.DocumentWriter(buf)
        mediabox = fitz.paper_rect("a4-l")
        story = fitz.Story(html=fallback_html)
        more = 1
        while more:
            dev = writer.begin_page(mediabox)
            more, _ = story.place(mediabox)
            story.draw(dev)
            writer.end_page()
        writer.close()
        return buf.getvalue()


STARTER_CUSTOM_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    @page { size: A4 landscape; margin: 0; }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      width: 297mm; height: 210mm;
      font-family: Georgia, serif;
      background: #FFFDF8; color: #111827;
      padding: 12mm;
    }
    .frame {
      width: 100%; height: 100%;
      border: 4px solid {{primary_color}};
      padding: 14mm 18mm;
      display: flex; flex-direction: column;
      justify-content: space-between; text-align: center;
    }
  </style>
</head>
<body>
  <div class="frame">
    <div>
      <img src="{{org_logo_url}}" alt="{{org_name}}" style="height:52px;object-fit:contain;" />
      <div style="font-family:sans-serif;font-size:12px;letter-spacing:3px;text-transform:uppercase;color:{{primary_color}};margin-top:8px;font-weight:800;">
        {{subtitle}}
      </div>
    </div>
    <div>
      <div style="font-size:14px;color:#64748B;font-style:italic;">Proudly presented to</div>
      <div style="font-size:42px;font-weight:700;margin:10px 0;">{{student_name}}</div>
      <div style="font-size:14px;color:#64748B;">for completing</div>
      <div style="font-size:24px;font-weight:700;color:{{primary_color}};margin-top:6px;">{{course_name}}</div>
      <div style="font-family:sans-serif;font-size:12px;color:#64748B;margin-top:6px;">Issued by {{org_name}} on {{completion_date}}</div>
    </div>
    <div style="display:flex;align-items:flex-end;justify-content:space-between;font-family:sans-serif;">
      <div style="text-align:left;">
        <img src="{{signature_url}}" alt="Signature" style="max-height:42px;object-fit:contain;" />
        <div style="border-top:1px solid #94A3B8;padding-top:4px;font-size:12px;font-weight:700;">{{signatory_name}}</div>
        <div style="font-size:10px;color:#64748B;">{{signatory_title}}</div>
      </div>
      <div style="text-align:right;">
        <img src="{{qr_code_data_url}}" alt="QR" style="width:64px;height:64px;" />
        <div style="font-size:9px;color:#64748B;font-family:monospace;">{{credential_id}}</div>
      </div>
    </div>
  </div>
</body>
</html>"""
