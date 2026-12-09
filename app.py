import os
import re
import json
import time
import hmac
import secrets
import base64
import psycopg2
from psycopg2.extras import DictCursor
from flask import Flask, render_template, render_template_string, request, redirect, url_for, session, send_file, jsonify, abort
from datetime import datetime
import pandas as pd
import io
import smtplib
import imaplib
import email
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
from email.header import Header, decode_header
import requests
from bs4 import BeautifulSoup
import urllib3
from urllib.parse import quote

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

app = Flask(__name__)

app.secret_key = os.environ.get('SECRET_KEY', 'super-secret-key-change-me')
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.environ.get('RENDER') == 'true':
    app.config['SESSION_COOKIE_SECURE'] = True

CRM_USERNAME = os.environ.get('CRM_USERNAME', 'admin')
CRM_PASSWORD = os.environ.get('CRM_PASSWORD', 'Mayer2026!')

# Прихована панель адміністратора (налаштовується через Environment Variables на Render)
ADMIN_PANEL_SLUG = (os.environ.get('ADMIN_PANEL_SLUG', 'owner-vault-7941') or 'owner-vault-7941').strip().strip('/')
if not ADMIN_PANEL_SLUG:
    ADMIN_PANEL_SLUG = 'owner-vault-7941'
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'owner')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'MayerOwner2026!')

try:
    SESSION_TIMEOUT_MINUTES = max(5, int(os.environ.get('SESSION_TIMEOUT_MINUTES', '60')))
except Exception:
    SESSION_TIMEOUT_MINUTES = 60

try:
    ADMIN_SESSION_TIMEOUT_MINUTES = max(5, int(os.environ.get('ADMIN_SESSION_TIMEOUT_MINUTES', '20')))
except Exception:
    ADMIN_SESSION_TIMEOUT_MINUTES = 20

_ADMIN_LOGIN_ATTEMPTS = {}  # {ip: [timestamps]}

DATABASE_URL = os.environ.get('DATABASE_URL')
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')

MAIL_SERVER = os.environ.get('MAIL_SERVER', 'mail.adm.tools')
MAIL_PORT = 465
MAIL_USERNAME = os.environ.get('MAIL_USERNAME')
MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD')

DEFAULT_FARM_TEMPLATE_NAME = "🚜 Фермерські господарства — Follow-Up (EN)"
DEFAULT_FARM_TEMPLATE_SUBJECT = "Your MAYER-PRO price list + warehouse availability in Slovakia"
DEFAULT_FARM_TEMPLATE_HTML = """<p style="margin: 0 0 16px 0; font-size: 20px; font-weight: bold; color: #111111; line-height: 1.3;">Dear [Name],</p>
<p style="margin: 0 0 14px 0; font-size: 15px; color: #212529; line-height: 1.6;">Following up on the <strong>MAYER-PRO</strong> catalogue you downloaded &mdash; as promised, please find our full price list attached for spare parts compatible with <strong>Väderstad, Horsch, Kverneland, and Maschio Gaspardo</strong>.</p>
<p style="margin: 0 0 10px 0; font-size: 15px; color: #212529; line-height: 1.6;">Ordering directly from our European warehouse in <strong>Senec, Slovakia</strong> gives you clear advantages:</p>
<ul style="margin: 0 0 18px 0; padding-left: 22px; font-size: 15px; color: #212529; line-height: 1.6;">
    <li style="margin-bottom: 6px;"><strong style="color: #111111;">Factory-direct prices</strong> &mdash; buy straight from the manufacturer with zero distributor markups.</li>
    <li style="margin-bottom: 6px;"><strong style="color: #111111;">Fast 24–48h dispatch</strong> &mdash; all listed wear parts are <strong>in stock</strong> and ready for immediate shipping across Europe.</li>
    <li style="margin-bottom: 6px;"><strong style="color: #111111;">High-grade boron steel</strong> &mdash; proven durability and maximum wear resistance in demanding soil conditions.</li>
</ul>
<div style="background-color: #F5F5F7; border-left: 4px solid #C8102E; padding: 14px 18px; margin: 0 0 18px 0; border-radius: 0 4px 4px 0;">
    <p style="margin: 0 0 6px 0; font-size: 16px; font-weight: bold; color: #111111;">Ready to order? (Minimum order: €600)</p>
    <p style="margin: 0; font-size: 15px; color: #212529; line-height: 1.55;">Reply to this email with the <strong>OEM part numbers and quantities</strong> you need (minimum order value is <strong>€600</strong>). We will immediately confirm availability, calculate delivery to your farm, and send you a ready-to-pay invoice.</p>
</div>
<p style="margin: 0 0 14px 0; font-size: 15px; color: #212529; line-height: 1.6;">Need help selecting the right wear parts for your specific machinery model or reaching the <strong>€600 minimum order</strong> for the upcoming season? Simply reply to this message &mdash; I will be happy to assist you.</p>"""


def get_db_connection():
    conn = psycopg2.connect(DATABASE_URL, sslmode='require')
    return conn


def calculate_clients_abc(conn, metric='actual', month_filter='', year_filter='', country_filter='',
                          countries_filter='', buyer_type_filter='', channel_filter='',
                          interest_filter='', deal_stage_filter='', brand_filter='',
                          status_filter='all', threshold_a=80.0, threshold_b=95.0):
    col = 'planned_amount' if metric == 'planned' else 'actual_amount'
    cur = conn.cursor(cursor_factory=DictCursor)

    join_cond = "c.id = sp.client_id"
    params = []
    if year_filter and str(year_filter).isdigit():
        join_cond += " AND COALESCE(sp.plan_year, 2026) = %s"
        params.append(int(year_filter))
    if month_filter:
        join_cond += " AND sp.month_name = %s"
        params.append(month_filter)

    sql = f"""
        SELECT c.id, c.name, c.country, c.buyer_type, c.acquisition_channel, c.is_active,
               c.interest_level, c.deal_stage, c.brands,
               c.manual_abc, c.manual_deals_count,
               COALESCE(SUM(sp.{col}), 0) AS total_sum,
               COUNT(CASE WHEN sp.{col} > 0 THEN 1 END) AS auto_deals_count
        FROM clients c
        LEFT JOIN sales_plans sp ON {join_cond}
        WHERE 1=1
    """

    if status_filter == 'active':
        sql += " AND c.is_active IS NOT FALSE"
    elif status_filter == 'archived':
        sql += " AND c.is_active IS FALSE"

    if countries_filter:
        c_list = [x.strip().lower() for x in countries_filter.split(',') if x.strip()]
        if c_list:
            placeholders = ', '.join(['%s'] * len(c_list))
            sql += f" AND LOWER(COALESCE(c.country, '')) IN ({placeholders})"
            params.extend(c_list)
    elif country_filter:
        sql += " AND LOWER(COALESCE(c.country, '')) = LOWER(%s)"
        params.append(country_filter)

    if buyer_type_filter:
        sql += " AND LOWER(COALESCE(c.buyer_type, 'не вказано')) = LOWER(%s)"
        params.append(buyer_type_filter)

    if channel_filter:
        if channel_filter.lower() == 'none':
            sql += " AND (c.acquisition_channel IS NULL OR c.acquisition_channel = '')"
        else:
            sql += " AND LOWER(COALESCE(c.acquisition_channel, '')) = LOWER(%s)"
            params.append(channel_filter)

    if interest_filter:
        sql += " AND LOWER(COALESCE(c.interest_level, 'не опрацьовано')) = LOWER(%s)"
        params.append(interest_filter)

    if deal_stage_filter:
        sql += " AND LOWER(COALESCE(c.deal_stage, 'none')) = LOWER(%s)"
        params.append(deal_stage_filter)

    if brand_filter:
        sql += " AND LOWER(COALESCE(c.brands, '')) LIKE LOWER(%s)"
        params.append(f"%{brand_filter}%")

    sql += " GROUP BY c.id"
    cur.execute(sql, params)
    rows = cur.fetchall()
    cur.close()

    prepared = []
    for r in rows:
        amt = float(r['total_sum'] or 0)
        auto_deals = int(r['auto_deals_count'] or 0)
        raw_manual_deals = r['manual_deals_count']
        if not month_filter and not year_filter and raw_manual_deals is not None:
            deals_count = max(0, int(raw_manual_deals))
            is_manual_deals = True
        else:
            deals_count = auto_deals
            is_manual_deals = False

        raw_manual_abc = (r['manual_abc'] or '').strip().upper()
        manual_cat = raw_manual_abc if raw_manual_abc in ('A', 'B', 'C') else ''

        prepared.append({
            'client_id': int(r['id']),
            'name': r['name'] or '',
            'country': r['country'] or '-',
            'buyer_type': r['buyer_type'] or 'не вказано',
            'acquisition_channel': r['acquisition_channel'] or '',
            'interest_level': r['interest_level'] or 'не опрацьовано',
            'deal_stage': r['deal_stage'] or 'none',
            'brands': r['brands'] or '',
            'is_active': r['is_active'] if r['is_active'] is not None else True,
            'manual_abc': manual_cat,
            'amount': round(amt, 2),
            'auto_deals_count': auto_deals,
            'deals_count': deals_count,
            'is_manual_deals': is_manual_deals,
            'manual_deals_count': int(raw_manual_deals) if raw_manual_deals is not None else None
        })

    grand_total = sum(x['amount'] for x in prepared if x['amount'] > 0)
    total_deals = sum(x['deals_count'] for x in prepared if x['deals_count'] > 0)

    for item in prepared:
        rev_share = (item['amount'] / grand_total * 100.0) if (grand_total > 0 and item['amount'] > 0) else 0.0
        deals_share = (item['deals_count'] / total_deals * 100.0) if (total_deals > 0 and item['deals_count'] > 0) else 0.0

        if metric == 'deals':
            score_pct = deals_share
            has_value = item['deals_count'] > 0 and total_deals > 0
        elif metric == 'combined':
            if grand_total > 0 and total_deals > 0:
                score_pct = 0.70 * rev_share + 0.30 * deals_share
            elif grand_total > 0:
                score_pct = rev_share
            elif total_deals > 0:
                score_pct = deals_share
            else:
                score_pct = 0.0
            has_value = score_pct > 0
        else:
            score_pct = rev_share
            has_value = item['amount'] > 0 and grand_total > 0

        item['_score_pct'] = score_pct
        item['_has_value'] = has_value
        item['avg_check'] = round(item['amount'] / item['deals_count'], 2) if (item['deals_count'] > 0 and item['amount'] > 0) else 0.0

    if metric == 'deals':
        prepared.sort(key=lambda x: (-x['deals_count'], -x['amount'], x['name'].lower()))
    elif metric == 'combined':
        prepared.sort(key=lambda x: (-x['_score_pct'], -x['amount'], -x['deals_count'], x['name'].lower()))
    else:
        prepared.sort(key=lambda x: (-x['amount'], -x['deals_count'], x['name'].lower()))

    abc_map = {}
    abc_list = []
    cum_pct_acc = 0.0
    prev_cum_pct = 0.0
    rank = 0

    for item in prepared:
        if item['_has_value']:
            rank += 1
            share_pct = item['_score_pct']
            cum_pct_acc = min(100.0, cum_pct_acc + share_pct)
            if prev_cum_pct < threshold_a:
                cat = 'A'
            elif prev_cum_pct < threshold_b:
                cat = 'B'
            else:
                cat = 'C'
            prev_cum_pct = cum_pct_acc
            item['rank'] = rank
        else:
            share_pct = 0.0
            cum_pct_acc_display = 100.0 if (grand_total > 0 or (metric in ('deals', 'combined') and total_deals > 0)) else 0.0
            cat = 'none'
            item['rank'] = None

        item['share_pct'] = round(share_pct, 2)
        item['cum_pct'] = round(cum_pct_acc if item['_has_value'] else cum_pct_acc_display, 2)
        item['category'] = cat
        item.pop('_score_pct', None)
        item.pop('_has_value', None)

        abc_map[item['client_id']] = item
        abc_list.append(item)

    return abc_map, abc_list, round(grand_total, 2)
def parse_float_safe(val, default=0.0):
    if val is None:
        return default
    s = str(val).strip().replace(' ', '').replace(',', '.')
    if not s:
        return default
    try:
        return max(0.0, float(s))
    except Exception:
        return default


def normalize_yes_no(val):
    return 'Так' if str(val or '').strip().lower() in ('так', 'yes', 'true', '1', '+', 'да') else 'Ні'


def resolve_price_source(select_val, custom_val=''):
    sel = (select_val or '').strip()
    if sel == '__custom__':
        return (custom_val or '').strip()
    return sel


LOST_DEMAND_PART_GROUPS = [
    'Робочі органи (ґрунтообробка)',
    'Робочі органи (посівна техніка)',
    'Запчастини до сівалок (висівні, дозуючі та пневмовузли)',
    'Ступиці, підшипники та вузли кочення',
    'Гідравліка, електрика та електроніка',
    'Запчастини до ґрунтообробної техніки (рама, підвіска, захист)',
    'Кріплення, ущільнення та витратні дрібниці',
    'Запчастини до розкидачів добрив та обприскувачів',
    'Потребує уточнення'
]


def normalize_manufacturer_type(val):
    s = str(val or '').strip().lower()
    if s in ('оригінал', 'оригинал', 'original', 'oem'):
        return 'Оригінал'
    if s in ('замінник', 'заменитель', 'аналог', 'aftermarket', 'replacement'):
        return 'Замінник'
    return ''


def resolve_part_group(select_val, custom_val=''):
    sel = (select_val or '').strip()
    if sel == '__custom__':
        val = (custom_val or '').strip()
    else:
        val = sel
    if val in ('-', '—'):
        return ''
    return val[:180]


UKR_MONTHS_LIST = [
    "Січень", "Лютий", "Березень", "Квітень", "Травень", "Червень",
    "Липень", "Серпень", "Вересень", "Жовтень", "Листопад", "Грудень"
]


def parse_float_eu(val, default=0.0):
    if val is None:
        return default
    s = str(val).strip().replace('\xa0', '').replace(' ', '').replace('€', '').replace('EUR', '').replace('eur', '')
    if not s:
        return default
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'):
            s = s.replace('.', '').replace(',', '.')
        else:
            s = s.replace(',', '')
    elif ',' in s:
        s = s.replace(',', '.')
    try:
        return float(s)
    except Exception:
        return default


def normalize_oem_article(code):
    s = (code or '').strip().upper()
    s = re.sub(r'\s*\([^)]*\)\s*$', '', s).strip()
    s = re.sub(r'[-_\s]?MK?$', '', s)
    return s


def parse_invoice_date_str(raw_dt):
    s = (raw_dt or '').strip()
    if not s:
        return ''
    if re.match(r'^\d{4}-\d{2}-\d{2}$', s):
        return s
    m_num = re.match(r'^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$', s)
    if m_num:
        d, m, y = m_num.group(1).zfill(2), m_num.group(2).zfill(2), m_num.group(3)
        if len(y) == 2:
            y = '20' + y
        return f"{y}-{m}-{d}"
    s_clean = re.sub(r'(\d+)(?:st|nd|rd|th)\b', r'\1', s, flags=re.IGNORECASE)
    for fmt in ('%d %b %Y', '%d %B %Y', '%d %b %y', '%d %B %y', '%b %d %Y', '%B %d %Y'):
        try:
            return datetime.strptime(s_clean, fmt).strftime('%Y-%m-%d')
        except Exception:
            pass
    return ''


INVOICE_SERVICE_KEYWORDS = (
    'transportation and freight forwarding', 'freight forwarding', 'transportation',
    'transport', 'freight', 'forwarding', 'delivery', 'shipping', 'courier',
    'logistics', 'доставк', 'перевезен', 'транспорт'
)
_HS_CODE_RE = re.compile(r'^\d{6,10}$|^\d{4,6}\s+\d{2}(?:\s+\d{2})?$')
_PART_CODE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9\-_/.]*(?:\s*\([A-Za-z0-9\-_/.]+\))?$')
_CODE_PLUS_HS_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9\-_/.]*(?:\s*\([A-Za-z0-9\-_/.]+\))?)\s+(\d{6,10}|\d{4,6}\s+\d{2}(?:\s+\d{2})?)$')
_CODE_PLUS_DESC_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9\-_/.]*(?:-[A-Za-z0-9]+|_[A-Za-z0-9]+))\s+(.+)$')
_ALT_CODE_PAREN_RE = re.compile(r'^\([A-Za-z0-9][A-Za-z0-9\-_/.]*\)$')
_STANDALONE_CODE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9\-_/.]*(?:-[A-Za-z0-9]+|_[A-Za-z0-9]+)$')


def is_invoice_shipping_service(description, code=''):
    """Визначає доставку виключно за ключовими словами (порожній артикул більше НЕ вважається доставкою)."""
    d_low = (description or '').lower()
    c_low = (code or '').strip().lower()
    return any(kw in d_low for kw in INVOICE_SERVICE_KEYWORDS) or any(kw in c_low for kw in INVOICE_SERVICE_KEYWORDS)


def extract_invoice_code_hs_desc(pre_qty):
    """Надійно розділяє CODE, HScode і DESCRIPTION навіть при склеюванні колонок одним пробілом."""
    code = ''
    hs_code = ''
    description = ''
    if not pre_qty:
        return code, hs_code, description

    if len(pre_qty) >= 3:
        code = pre_qty[0]
        if _HS_CODE_RE.match(pre_qty[1]):
            hs_code = pre_qty[1]
            description = ' '.join(pre_qty[2:])
        else:
            description = ' '.join(pre_qty[1:])
    elif len(pre_qty) == 2:
        p0, p1 = pre_qty[0], pre_qty[1]
        m_ch = _CODE_PLUS_HS_RE.match(p0)
        if m_ch:
            code = m_ch.group(1).strip()
            hs_code = m_ch.group(2).strip()
            description = p1
        elif _HS_CODE_RE.match(p0):
            hs_code = p0
            description = p1
            m_lead = _CODE_PLUS_DESC_RE.match(p1)
            if m_lead:
                code = m_lead.group(1).strip()
        elif _PART_CODE_RE.match(p0) and len(p0) <= 32 and not is_invoice_shipping_service(p0):
            code = p0
            description = p1
        else:
            description = ' '.join(pre_qty)
    elif len(pre_qty) == 1:
        p0 = pre_qty[0]
        if is_invoice_shipping_service(p0):
            description = p0
        else:
            m_lead = _CODE_PLUS_DESC_RE.match(p0)
            if m_lead:
                code = m_lead.group(1).strip()
                rest = m_lead.group(2).strip()
                m_hs = re.match(r'^(\d{6,10}|\d{4,6}\s+\d{2}\s+\d{2})\s+(.+)$', rest)
                if m_hs:
                    hs_code = m_hs.group(1).strip()
                    description = m_hs.group(2).strip()
                else:
                    description = p0
            else:
                description = p0

    return code.strip(), hs_code.strip(), description.strip()


def parse_mayer_invoice_pdf_text(layout_text):
    result = {
        'invoice_number': '',
        'invoice_date': '',
        'buyer_name': '',
        'total_amount': 0.0,
        'vat_pct': 0.0,
        'items': []
    }
    if not layout_text:
        return result

    m_inv = re.search(
        r'(?:Proforma\s+)?Invoice\s*(?:№|No\.?|#)?\s*:?\s*([A-Za-z0-9/\-]+)\s+(?:dd|dated|from)\s+([0-9]{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{2,4}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2})',
        layout_text, re.IGNORECASE
    )
    if m_inv:
        result['invoice_number'] = m_inv.group(1).strip()
        result['invoice_date'] = parse_invoice_date_str(m_inv.group(2))
    else:
        m_num = re.search(r'(?:Proforma\s+)?Invoice\s*(?:№|No\.?|#)\s*:?\s*([A-Za-z0-9/\-]+)', layout_text, re.IGNORECASE)
        if m_num:
            result['invoice_number'] = m_num.group(1).strip()
        m_dt = re.search(
            r'(?:Date|dd)\s*:?\s*([0-9]{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{2,4}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2})',
            layout_text, re.IGNORECASE
        )
        if m_dt:
            result['invoice_date'] = parse_invoice_date_str(m_dt.group(1))

    m_buyer = re.search(r'The Buyer\s+([^\n]+)', layout_text, re.IGNORECASE)
    if m_buyer:
        result['buyer_name'] = m_buyer.group(1).strip()

    m_tot = re.search(r'TOTAL\s+GROSS\s+VALUES,\s*EUR\s*:?\s*([\d\s.,]+)', layout_text, re.IGNORECASE)
    if not m_tot:
        m_tot = re.search(r'TOTAL\s+VALUES,\s*EUR\s*:?\s*([\d\s.,]+)', layout_text, re.IGNORECASE)
    if m_tot:
        result['total_amount'] = round(parse_float_eu(m_tot.group(1)), 2)

    m_vat = re.search(r'VAT,\s*%\s*:?\s*([\d.,]+)', layout_text, re.IGNORECASE)
    if m_vat:
        result['vat_pct'] = parse_float_eu(m_vat.group(1))

    num_re = re.compile(r'^\d{1,3}(?:[ \xa0]\d{3})*(?:[.,]\d+)?$|^\d+(?:[.,]\d+)?$')
    lines = layout_text.splitlines()
    in_table = False
    pending_code = ''
    for line in lines:
        if re.search(r'ITEM\s+NO\.?', line, re.IGNORECASE) and re.search(r'DESCRIPTION', line, re.IGNORECASE):
            in_table = True
            continue
        if in_table and re.search(r'TOTAL\s+(?:VALUES|GROSS|BOXES|AMOUNT)|\bTotal\s{2,}Total\b', line, re.IGNORECASE):
            break
        if not in_table:
            continue
        stripped = line.strip()
        if not stripped or re.match(r'^EUR/PCS$', stripped, re.IGNORECASE):
            continue

        m_row = re.match(r'^\s*(\d+)\s{2,}(.+)$', line)
        if not m_row and re.search(r'(?:\d+%\s+|\d+[.,]\d{2}\s*$)', line):
            m_row = re.match(r'^\s*(\d+)\s+(.+)$', line)

        if not m_row:
            if _ALT_CODE_PAREN_RE.match(stripped) and result['items']:
                prev_art = result['items'][-1]['article']
                if prev_art and stripped not in prev_art:
                    result['items'][-1]['article'] = f"{prev_art} {stripped}".strip()
                elif not prev_art:
                    result['items'][-1]['article'] = stripped
            elif _STANDALONE_CODE_RE.match(stripped) and len(stripped) <= 28:
                pending_code = stripped
            elif result['items'] and len(stripped) <= 60 and not re.search(r'\d+[.,]\d{2}$', stripped):
                if not re.search(r'^(?:ITEM|CODE|DESCRIPTION|TOTAL)', stripped, re.IGNORECASE):
                    result['items'][-1]['description'] = (result['items'][-1]['description'] + ' ' + stripped).strip()
            continue

        item_no = int(m_row.group(1))
        rest = m_row.group(2).strip()
        cols = [c.strip() for c in re.split(r'\s{2,}', rest) if c.strip()]
        if len(cols) < 3:
            pending_code = ''
            continue

        vat_idx = None
        for idx, tok in enumerate(cols):
            if re.match(r'^\d+(?:[.,]\d+)?%$', tok):
                vat_idx = idx
                break

        code = ''
        hs_code = ''
        description = ''
        qty = 1.0
        unit_price = 0.0
        amount = 0.0

        if vat_idx is not None and vat_idx >= 2:
            left_cols = cols[:vat_idx]
            right_cols = cols[vat_idx + 1:]
            qty = parse_float_eu(left_cols[-1], 1.0)
            pre_qty = left_cols[:-1]

            if len(right_cols) >= 3:
                unit_price = parse_float_eu(right_cols[-2], 0.0)
                amount = parse_float_eu(right_cols[-1], 0.0)
            elif len(right_cols) == 2:
                unit_price = parse_float_eu(right_cols[0], 0.0)
                amount = parse_float_eu(right_cols[1], 0.0)
            elif len(right_cols) == 1:
                amount = parse_float_eu(right_cols[0], 0.0)
                unit_price = round(amount / qty, 2) if qty > 0 else amount

            code, hs_code, description = extract_invoice_code_hs_desc(pre_qty)
        else:
            num_tail = []
            i = len(cols) - 1
            while i >= 0 and len(num_tail) < 3 and num_re.match(cols[i]):
                num_tail.insert(0, cols[i])
                i -= 1
            if len(num_tail) < 2:
                pending_code = ''
                continue
            pre_nums = cols[:i + 1]
            if len(num_tail) == 3:
                qty = parse_float_eu(num_tail[0], 1.0)
                unit_price = parse_float_eu(num_tail[1], 0.0)
                amount = parse_float_eu(num_tail[2], 0.0)
            else:
                qty = 1.0
                unit_price = parse_float_eu(num_tail[0], 0.0)
                amount = parse_float_eu(num_tail[1], 0.0)

            code, hs_code, description = extract_invoice_code_hs_desc(pre_nums)

        if not code and pending_code and not is_invoice_shipping_service(description):
            code = pending_code
        pending_code = ''

        result['items'].append({
            'item_no': item_no,
            'article': code,
            'oem_article': normalize_oem_article(code),
            'hs_code': hs_code,
            'description': description,
            'quantity': round(qty, 2),
            'unit_price': round(unit_price, 2),
            'amount': round(amount, 2),
            'is_service': False
        })

    # Фінальна перевірка кожної позиції (після склеювання багаторядкових описів):
    # ігноруємо ТІЛЬКИ реальну доставку ("Transportation and Freight Forwarding Services" тощо)
    for it in result['items']:
        it['is_service'] = is_invoice_shipping_service(it.get('description'), it.get('article'))

    if result['total_amount'] == 0.0 and result['items']:
        result['total_amount'] = round(sum(i['amount'] for i in result['items']), 2)

    return result


def parse_invoice_pdf_via_gemini(pdf_bytes):
    if not GEMINI_API_KEY:
        return None
    try:
        b64_data = base64.b64encode(pdf_bytes).decode('ascii')
        prompt = """Extract invoice data from this PDF commercial invoice.
Return ONLY valid JSON without markdown fences in this exact format:
{
  "invoice_number": "202611251",
  "invoice_date": "YYYY-MM-DD",
  "buyer_name": "Buyer Company Name",
  "total_amount": 215.40,
  "vat_pct": 0,
  "items": [
    {
      "item_no": 1,
      "article": "419003-M",
      "hs_code": "7307298090",
      "description": "419003-M Bushing",
      "quantity": 15,
      "unit_price": 3.00,
      "amount": 45.00,
      "is_service": false
    }
  ]
}
Set is_service=true for shipping/transportation/freight/delivery lines."""
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={str(GEMINI_API_KEY).strip()}"
        payload = {
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": "application/pdf", "data": b64_data}},
                    {"text": prompt}
                ]
            }],
            "generationConfig": {"temperature": 0.0}
        }
        res = requests.post(url, json=payload, timeout=25)
        res_data = res.json()
        if 'candidates' not in res_data:
            return None
        raw_txt = res_data['candidates'][0]['content']['parts'][0]['text']
        raw_txt = raw_txt.replace('```json', '').replace('```', '').strip()
        data = json.loads(raw_txt)
        parsed_items = []
        for idx, it in enumerate(data.get('items') or [], 1):
            code = str(it.get('article') or '').strip()
            desc = str(it.get('description') or '').strip()
            qty = parse_float_eu(it.get('quantity'), 1.0)
            u_price = parse_float_eu(it.get('unit_price'), 0.0)
            amt = parse_float_eu(it.get('amount'), round(qty * u_price, 2))
            is_srv = is_invoice_shipping_service(desc, code)
            parsed_items.append({
                'item_no': int(it.get('item_no') or idx),
                'article': code,
                'oem_article': normalize_oem_article(code),
                'hs_code': str(it.get('hs_code') or '').strip(),
                'description': desc,
                'quantity': round(qty, 2),
                'unit_price': round(u_price, 2),
                'amount': round(amt, 2),
                'is_service': is_srv
            })
        return {
            'invoice_number': str(data.get('invoice_number') or '').strip(),
            'invoice_date': str(data.get('invoice_date') or '').strip(),
            'buyer_name': str(data.get('buyer_name') or '').strip(),
            'total_amount': round(parse_float_eu(data.get('total_amount'), sum(i['amount'] for i in parsed_items)), 2),
            'vat_pct': parse_float_eu(data.get('vat_pct'), 0.0),
            'items': parsed_items
        }
    except Exception as e:
        print(f"❌ Помилка Gemini-парсингу PDF: {e}")
        return None


def parse_mayer_invoice_pdf_bytes(pdf_bytes, filename=''):
    parsed = None
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        layout_parts = []
        for page in reader.pages:
            try:
                layout_parts.append(page.extract_text(extraction_mode="layout") or "")
            except TypeError:
                layout_parts.append(page.extract_text() or "")
        layout_text = "\n".join(layout_parts)
        parsed = parse_mayer_invoice_pdf_text(layout_text)
    except Exception as e:
        print(f"⚠️ pypdf парсинг недоступний або не вдався ({e}), пробуємо Gemini...")

    if (not parsed or not parsed.get('items')) and GEMINI_API_KEY:
        ai_parsed = parse_invoice_pdf_via_gemini(pdf_bytes)
        if ai_parsed and (ai_parsed.get('items') or ai_parsed.get('total_amount', 0) > 0):
            parsed = ai_parsed

    if not parsed:
        parsed = {
            'invoice_number': '',
            'invoice_date': '',
            'buyer_name': '',
            'total_amount': 0.0,
            'vat_pct': 0.0,
            'items': []
        }

    if not parsed.get('invoice_number') and filename:
        parsed['invoice_number'] = os.path.splitext(os.path.basename(filename))[0]
    if not parsed.get('invoice_date'):
        parsed['invoice_date'] = datetime.now().strftime("%Y-%m-%d")

    goods_sum = round(sum(i['amount'] for i in parsed['items'] if not i.get('is_service')), 2)
    ship_sum = round(sum(i['amount'] for i in parsed['items'] if i.get('is_service')), 2)
    if parsed['total_amount'] <= 0 and (goods_sum + ship_sum) > 0:
        parsed['total_amount'] = round(goods_sum + ship_sum, 2)
    elif goods_sum == 0 and ship_sum == 0 and parsed['total_amount'] > 0:
        goods_sum = parsed['total_amount']

    parsed['goods_amount'] = goods_sum
    parsed['shipping_amount'] = ship_sum
    return parsed


def recalculate_invoice_totals(cursor, invoice_id):
    cursor.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN is_service IS NOT TRUE THEN amount ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN is_service IS TRUE THEN amount ELSE 0 END), 0),
            COALESCE(SUM(amount), 0)
        FROM client_invoice_items
        WHERE invoice_id = %s
    """, (invoice_id,))
    row = cursor.fetchone()
    g_amt = round(float(row[0] or 0), 2)
    s_amt = round(float(row[1] or 0), 2)
    t_amt = round(float(row[2] or 0), 2)
    cursor.execute(
        "UPDATE client_invoices SET goods_amount = %s, shipping_amount = %s, total_amount = %s WHERE id = %s",
        (g_amt, s_amt, t_amt, invoice_id)
    )


def extract_year_month_from_date(date_str):
    s = str(date_str or '').strip()
    m = re.match(r'^(\d{4})-(\d{2})', s)
    if m:
        yr = int(m.group(1))
        mo = int(m.group(2))
        if 1 <= mo <= 12:
            return yr, UKR_MONTHS_LIST[mo - 1]
    now = datetime.now()
    return now.year, UKR_MONTHS_LIST[now.month - 1]


def sync_client_invoices_to_sales_plans(cursor, client_id, years_to_sync=None):
    """
    Синхронізує фактичні продажі клієнта у sales_plans (Річний план) за інвойсами:
    - Враховує ТІЛЬКИ вартість товарів (goods_amount); доставка ігнорується.
    - Для кожного року з years_to_sync замінює наявний факт (actual_amount) сумою всіх
      інвойсів клієнта за відповідний місяць і рік (якщо інвойсів кілька — суми додаються).
    - Заплановані суми (planned_amount) зберігаються без змін.
    - Рядки з planned_amount = 0 та actual_amount = 0 видаляються.
    """
    cursor.execute(
        "SELECT invoice_date, COALESCE(goods_amount, 0) FROM client_invoices WHERE client_id = %s",
        (client_id,)
    )
    inv_rows = cursor.fetchall()

    by_year_month = {}
    for r in inv_rows:
        inv_date = str(r[0] or '').strip()
        goods_amt = float(r[1] or 0.0)
        yr, m_name = extract_year_month_from_date(inv_date)
        yr_dict = by_year_month.setdefault(yr, {})
        bucket = yr_dict.setdefault(m_name, {'sum': 0.0, 'max_date': ''})
        bucket['sum'] = round(bucket['sum'] + goods_amt, 2)
        if inv_date and inv_date > bucket['max_date']:
            bucket['max_date'] = inv_date

    target_years = set()
    if years_to_sync:
        for y in years_to_sync:
            if y is not None:
                target_years.add(int(y))
    target_years.update(by_year_month.keys())

    for yr in sorted(target_years):
        # 1. Замінюємо попередній факт за цей рік (зберігаючи planned_amount)
        cursor.execute(
            "UPDATE sales_plans SET actual_amount = 0, payment_date = NULL WHERE client_id = %s AND COALESCE(plan_year, 2026) = %s",
            (client_id, yr)
        )

        # 2. Записуємо суму товарів (без доставки) по місяцях
        for m_name, data in by_year_month.get(yr, {}).items():
            goods_sum = round(data['sum'], 2)
            latest_dt = data['max_date'] or None
            if goods_sum <= 0:
                continue

            cursor.execute(
                """SELECT id FROM sales_plans
                   WHERE client_id = %s AND COALESCE(plan_year, 2026) = %s AND month_name = %s
                   ORDER BY COALESCE(planned_amount, 0) DESC, id ASC LIMIT 1""",
                (client_id, yr, m_name)
            )
            existing = cursor.fetchone()
            if existing:
                cursor.execute(
                    "UPDATE sales_plans SET actual_amount = %s, payment_date = %s WHERE id = %s",
                    (goods_sum, latest_dt, int(existing[0]))
                )
            else:
                cursor.execute(
                    """INSERT INTO sales_plans (client_id, planned_amount, month_name, actual_amount, payment_date, plan_year)
                       VALUES (%s, 0, %s, %s, %s, %s)""",
                    (client_id, m_name, goods_sum, latest_dt, yr)
                )

        # 3. Очищуємо порожні рядки (план = 0 і факт = 0)
        cursor.execute(
            """DELETE FROM sales_plans
               WHERE client_id = %s AND COALESCE(plan_year, 2026) = %s
                 AND COALESCE(planned_amount, 0) = 0 AND COALESCE(actual_amount, 0) = 0""",
            (client_id, yr)
        )


def style_excel_worksheet(ws, header_fill_hex="1F2937", currency_cols=None, pct_cols=None, int_cols=None, total_row_idx=None):
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    currency_cols = set(currency_cols or [])
    pct_cols = set(pct_cols or [])
    int_cols = set(int_cols or [])

    header_fill = PatternFill(start_color=header_fill_hex, end_color=header_fill_hex, fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    thin_side = Side(style="thin", color="CBD5E1")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    max_row = ws.max_row
    max_col = ws.max_column

    if max_row >= 1 and max_col >= 1:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(max_col)}{max_row}"

    for c_idx in range(1, max_col + 1):
        cell = ws.cell(row=1, column=c_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 24

    for r_idx in range(2, max_row + 1):
        is_total = (total_row_idx is not None and r_idx == total_row_idx)
        for c_idx in range(1, max_col + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.border = border
            if is_total:
                cell.fill = total_fill
                cell.font = Font(bold=True, size=10)
            elif r_idx % 2 == 1:
                cell.fill = zebra_fill

            if c_idx in currency_cols:
                cell.number_format = '#,##0.00'
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif c_idx in pct_cols:
                cell.number_format = '0.0'
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif c_idx in int_cols:
                cell.number_format = '#,##0'
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(vertical="center", wrap_text=True)

    for c_idx in range(1, max_col + 1):
        col_letter = get_column_letter(c_idx)
        max_len = 0
        for r_idx in range(1, max_row + 1):
            v = ws.cell(row=r_idx, column=c_idx).value
            if v is not None:
                s = str(v)
                if s.startswith('='):
                    max_len = max(max_len, 14)
                else:
                    line_max = max((len(p) for p in s.split('\n')), default=0)
                    max_len = max(max_len, line_max)
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 11), 42)


def add_excel_bar_chart(
    target_ws, anchor, title, data_ws, cat_col, val_cols,
    min_row=2, max_row=2, chart_type="col", grouping="clustered",
    colors=None, width=16.5, height=9.5, y_title="EUR"
):
    """Додає охайну редаговану стовпчикову/горизонтальну діаграму Excel."""
    if max_row < min_row or not val_cols:
        return None
    from openpyxl.chart import BarChart, Reference

    chart = BarChart()
    chart.type = chart_type
    chart.style = 10
    chart.grouping = grouping
    if grouping == "stacked":
        chart.overlap = 100
    chart.title = title
    chart.y_axis.title = y_title if chart_type == "col" else None
    chart.x_axis.title = y_title if chart_type == "bar" else None
    chart.width = width
    chart.height = height
    chart.legend.position = "t" if len(val_cols) > 1 else "r"
    if len(val_cols) == 1:
        chart.legend = None

    cats = Reference(data_ws, min_col=cat_col, min_row=min_row, max_row=max_row)
    for idx, col_idx in enumerate(val_cols):
        data_ref = Reference(data_ws, min_col=col_idx, min_row=1, max_row=max_row)
        chart.add_data(data_ref, titles_from_data=True)
        if colors and idx < len(colors) and chart.series:
            chart.series[-1].graphicalProperties.solidFill = colors[idx]
            chart.series[-1].graphicalProperties.line.solidFill = colors[idx]

    chart.set_categories(cats)
    chart.y_axis.majorGridlines = chart.y_axis.majorGridlines
    target_ws.add_chart(chart, anchor)
    return chart


def add_excel_pie_chart(
    target_ws, anchor, title, data_ws, cat_col, val_col,
    min_row=2, max_row=2, doughnut=True, width=15.0, height=9.5
):
    """Додає кругову або кільцеву діаграму Excel із підписами часток (%)."""
    if max_row < min_row:
        return None
    from openpyxl.chart import PieChart, DoughnutChart, Reference
    from openpyxl.chart.label import DataLabelList

    chart = DoughnutChart() if doughnut else PieChart()
    chart.style = 10
    chart.title = title
    chart.width = width
    chart.height = height
    chart.legend.position = "r"

    data_ref = Reference(data_ws, min_col=val_col, min_row=1, max_row=max_row)
    cats_ref = Reference(data_ws, min_col=cat_col, min_row=min_row, max_row=max_row)
    chart.add_data(data_ref, titles_from_data=True)
    chart.set_categories(cats_ref)

    chart.dataLabels = DataLabelList()
    chart.dataLabels.showPercent = True
    chart.dataLabels.showVal = False
    chart.dataLabels.showCatName = False
    chart.dataLabels.showSerName = False

    target_ws.add_chart(chart, anchor)
    return chart


def _is_ajax_request():
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json


def _is_valid_crm_session():
    if not session.get('logged_in') or not session.get('tab_token'):
        return False
    last_active = session.get('last_active', 0)
    now_ts = int(time.time())
    if not last_active or (now_ts - int(last_active)) > (SESSION_TIMEOUT_MINUTES * 60):
        return False
    return True


def _is_valid_admin_session():
    if not session.get('admin_logged_in') or not session.get('admin_tab_token'):
        return False
    last_active = session.get('admin_last_active', 0)
    now_ts = int(time.time())
    if not last_active or (now_ts - int(last_active)) > (ADMIN_SESSION_TIMEOUT_MINUTES * 60):
        return False
    return True


def login_required(f):
    from functools import wraps
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not _is_valid_crm_session():
            session.pop('logged_in', None)
            session.pop('tab_token', None)
            session.pop('last_active', None)
            if _is_ajax_request():
                return jsonify({'success': False, 'auth_required': True, 'message': 'Сесія завершилась. Увійдіть повторно.'}), 401
            return redirect(url_for('login'))
        session['last_active'] = int(time.time())
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not _is_valid_admin_session():
            session.pop('admin_logged_in', None)
            session.pop('admin_tab_token', None)
            session.pop('admin_last_active', None)
            abort(404)
        session['admin_last_active'] = int(time.time())
        return f(*args, **kwargs)
    return decorated_function


@app.after_request
def enforce_session_security_headers(response):
    # Забороняємо кешування сторінок CRM та адмін-панелі (кнопка "Назад" не покаже дані після виходу)
    if request.endpoint != 'static':
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, private, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

    # Вбудовуємо миттєву перевірку sessionStorage у кожну HTML-сторінку CRM:
    # при відкритті нової вкладки або повторному відкритті браузера система одразу вимагає логін і пароль
    skip_endpoints = {'login', 'logout', 'static', 'hidden_admin_panel', 'hidden_admin_logout'}
    if (
        response.status_code == 200
        and response.mimetype == 'text/html'
        and request.endpoint not in skip_endpoints
        and session.get('logged_in')
        and session.get('tab_token')
    ):
        try:
            html_text = response.get_data(as_text=True)
            tok_js = json.dumps(str(session.get('tab_token')))
            guard_snippet = (
                '<style id="crm-auth-cloak">html{visibility:hidden!important}</style>'
                '<script>(function(){'
                'var t=' + tok_js + ';'
                'try{if(sessionStorage.getItem("crm_tab_token")!==t){window.location.replace("/logout");return;}}catch(e){}'
                'var s=document.getElementById("crm-auth-cloak");if(s)s.remove();'
                '})();'
                'window.addEventListener("pageshow",function(ev){'
                'if(ev.persisted){try{if(sessionStorage.getItem("crm_tab_token")!==' + tok_js + '){window.location.replace("/logout");}}catch(e){window.location.replace("/logout");}}'
                '});</script>'
            )
            m_head = re.search(r'<head\b[^>]*>', html_text, flags=re.IGNORECASE)
            if m_head:
                pos = m_head.end()
                html_text = html_text[:pos] + guard_snippet + html_text[pos:]
            else:
                html_text = guard_snippet + html_text
            response.set_data(html_text)
        except Exception:
            pass
    return response

def decode_email_body(msg):
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition"))
            if content_type == "text/plain" and "attachment" not in content_disposition:
                charset = part.get_content_charset() or 'utf-8'
                try:
                    payload = part.get_payload(decode=True)
                    body = payload.decode(charset, errors='ignore')
                    break
                except Exception:
                    pass
    else:
        charset = msg.get_content_charset() or 'utf-8'
        try:
            payload = msg.get_payload(decode=True)
            body = payload.decode(charset, errors='ignore')
        except Exception:
            body = "[Помилка декодування тексту листа]"
            
    return body.strip()

def make_links_clickable(text):
    url_pattern = re.compile(r'(https?://[^\s<]+|www\.[^\s<]+)')
    
    def replace_url(match):
        url = match.group(0)
        trailing = ""
        while url and url[-1] in '.,!?;:)':
            trailing = url[-1] + trailing
            url = url[:-1]
            
        href = url if url.startswith('http') else 'http://' + url
        return f'<a href="{href}" target="_blank" style="color: #0d6efd; text-decoration: underline; font-weight: 500;">{url}</a>{trailing}'
    
    return url_pattern.sub(replace_url, text)

def format_text_to_html(raw_text):
    raw_text = raw_text.strip().replace("\r\n", "\n").replace("\r", "\n")
    text_with_links = make_links_clickable(raw_text)
    
    paragraphs = text_with_links.split("\n\n")
    html_paragraphs = []
    for p in paragraphs:
        if p.strip():
            p_formatted = p.strip().replace("\n", "<br>")
            html_paragraphs.append(f'<p style="margin: 0 0 16px 0; line-height: 1.6;">{p_formatted}</p>')
            
    return "".join(html_paragraphs)

def get_available_banners():
    banners_dir = os.path.join(app.root_path, 'static', 'banners')
    if not os.path.exists(banners_dir):
        return []
    allowed_ext = ('.jpg', '.jpeg', '.png', '.webp', '.gif')
    files = [
        f for f in os.listdir(banners_dir)
        if os.path.isfile(os.path.join(banners_dir, f)) and f.lower().endswith(allowed_ext)
    ]
    return sorted(files)

def get_available_prices():
    prices_dir = os.path.join(app.root_path, 'static', 'prices')
    if not os.path.exists(prices_dir):
        return []
    allowed_ext = ('.xlsx', '.xls', '.pdf', '.csv', '.docx', '.doc', '.zip')
    files = [
        f for f in os.listdir(prices_dir)
        if os.path.isfile(os.path.join(prices_dir, f)) and f.lower().endswith(allowed_ext)
    ]
    return sorted(files)

def send_email_notification(to_email, subject, body_text, promo_banner=None, server_attachments=None, uploaded_files=None, body_html=None):
    if not MAIL_USERNAME or not MAIL_PASSWORD:
        print("⚠️ Налаштування пошти відсутні в змінних оточення Render!")
        return False
    try:
        html_body = body_html.strip() if (body_html and body_html.strip()) else format_text_to_html(body_text)
        logo_url = "https://my-crm-q24n.onrender.com/static/logotipnew.png"

        banner_html = ""
        if promo_banner:
            banner_url = f"https://my-crm-q24n.onrender.com/static/banners/{quote(promo_banner)}"
            banner_html = f"""
            <div style="margin-bottom: 25px;">
                <img src="{banner_url}" alt="MAYER PRO Promotion" style="max-width: 100%; height: auto; display: block; border-radius: 4px; border: 1px solid #dee2e6;">
            </div>
            """

        html_content = f"""
        <html>
        <body style="font-family: 'Aptos', Calibri, Arial, sans-serif; color: #212529; font-size: 15px;">
            {banner_html}
            <div style="margin-bottom: 30px;">
                {html_body}
            </div>
            <hr style="border: none; border-top: 1px solid #dee2e6; margin-top: 30px; margin-bottom: 20px;">
            <table border="0" cellpadding="0" cellspacing="0" style="color: #212529;">
                <tr>
                    <td style="vertical-align: top; padding-right: 20px;">
                        <img src="{logo_url}" alt="Mayer Pro Logo" width="220" style="display: block; max-width: 100%; height: auto;">
                    </td>
                    <td style="vertical-align: top; border-left: 2px solid #dc3545; padding-left: 15px; font-size: 16px;">
                        <span style="color: #6c757d; font-style: italic;">Z poważaniem / Kindly regards</span><br><br>
                        <strong style="font-size: 18px;">Dmytro Petrychenko</strong><br>
                        <span style="color: #495057; font-weight: 500;">Regional spare parts manager</span><br>
                        <strong style="color: #dc3545;">MAYER PRO S.r.o.</strong><br>
                        📱 +421 907 933 441<br>
                        📱 +48 501 166 523<br>
                        🌐 <a href="https://mayer-pro.com/en" target="_blank" style="color: #0d6efd; text-decoration: none;">mayer-pro.com/en</a><br>
                        📧 <a href="mailto:sales@mayer-pro.com" style="color: #0d6efd; text-decoration: none;">sales@mayer-pro.com</a>
                    </td>
                </tr>
                <tr>
                    <td colspan="2" style="padding-top: 15px; font-size: 12px; color: #6c757d; border-top: 1px dashed #dee2e6; margin-top: 15px;">
                        <strong>Mayer Pro s.r.o.</strong> | Address: Jegenesska, 9, 82103 Bratislava, Slovakia<br>
                        <strong>VAT-nr:</strong> SK 2121592088
                    </td>
                </tr>
            </table>
        </body>
        </html>
        """

        msg = MIMEMultipart()
        msg['Subject'] = Header(subject, 'utf-8')
        msg['From'] = MAIL_USERNAME
        msg['To'] = to_email

        msg.attach(MIMEText(html_content, 'html', 'utf-8'))

        # Прикріплення прайсів із папки static/prices
        if server_attachments:
            prices_dir = os.path.join(app.root_path, 'static', 'prices')
            for fname in server_attachments:
                safe_name = os.path.basename(fname)
                file_path = os.path.join(prices_dir, safe_name)
                if os.path.isfile(file_path):
                    with open(file_path, 'rb') as f:
                        part = MIMEBase('application', 'octet-stream')
                        part.set_payload(f.read())
                    encoders.encode_base64(part)
                    part.add_header('Content-Disposition', 'attachment', filename=('utf-8', '', safe_name))
                    msg.attach(part)

        # Прикріплення додаткових файлів із комп'ютера
        if uploaded_files:
            for uploaded in uploaded_files:
                if uploaded and uploaded.filename:
                    safe_name = os.path.basename(uploaded.filename)
                    part = MIMEBase('application', 'octet-stream')
                    part.set_payload(uploaded.read())
                    encoders.encode_base64(part)
                    part.add_header('Content-Disposition', 'attachment', filename=('utf-8', '', safe_name))
                    msg.attach(part)

        server = smtplib.SMTP_SSL(MAIL_SERVER, MAIL_PORT)
        server.login(MAIL_USERNAME, MAIL_PASSWORD)
        server.sendmail(MAIL_USERNAME, [to_email], msg.as_string())
        server.quit()
        return True
    except Exception as e:
        print(f"❌ Помилка SMTP відправки: {str(e)}")
        return False

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS clients (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            country TEXT,
            address TEXT,
            contact_person TEXT,
            position TEXT,
            phone TEXT,
            email TEXT,
            website TEXT,
            buyer_type TEXT,
            acquisition_channel TEXT,
            created_at TEXT,
            brands TEXT,
            contact_person_2 TEXT,
            position_2 TEXT,
            phone_2 TEXT,
            email_2 TEXT,
            interest_level TEXT,
            next_event_date TEXT,
            next_event_type TEXT,
            mayer_reg TEXT,
            whatsapp_1 TEXT,
            whatsapp_2 TEXT,
            is_active BOOLEAN DEFAULT TRUE,
            deactivation_reason TEXT,
            deal_stage TEXT DEFAULT 'none',
            aftermarket_companies TEXT,
            eima_meeting TEXT,
            promo_offer_brand TEXT,
            promo_offer_part TEXT,
            manual_abc TEXT,
            manual_deals_count INTEGER
        )
    ''')
    
    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='clients'")
    existing_columns = [row[0] for row in cursor.fetchall()]
    
    new_fields = {
        'website': 'TEXT', 'buyer_type': 'TEXT', 'acquisition_channel': 'TEXT', 'created_at': 'TEXT', 'brands': 'TEXT', 'position': 'TEXT',
        'contact_person_2': 'TEXT', 'position_2': 'TEXT', 'phone_2': 'TEXT', 'email_2': 'TEXT',
        'interest_level': 'TEXT', 'next_event_date': 'TEXT', 'next_event_type': 'TEXT', 'mayer_reg': 'TEXT',
        'whatsapp_1': 'TEXT', 'whatsapp_2': 'TEXT', 'is_active': 'BOOLEAN DEFAULT TRUE', 'deactivation_reason': 'TEXT',
        'deal_stage': "TEXT DEFAULT 'none'",
        'aftermarket_companies': 'TEXT',
        'eima_meeting': 'TEXT',
        'promo_offer_brand': 'TEXT',
        'promo_offer_part': 'TEXT',
        'manual_abc': 'TEXT',
        'manual_deals_count': 'INTEGER'
    }
    
    for field, f_type in new_fields.items():
        if field not in existing_columns:
            cursor.execute(f"ALTER TABLE clients ADD COLUMN {field} {f_type};")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS negotiations (
            id SERIAL PRIMARY KEY,
            client_id INTEGER,
            date TEXT,
            result TEXT,
            author TEXT,
            FOREIGN KEY (client_id) REFERENCES clients (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='negotiations'")
    existing_neg_columns = [row[0] for row in cursor.fetchall()]
    if 'author' not in existing_neg_columns:
        cursor.execute("ALTER TABLE negotiations ADD COLUMN author TEXT DEFAULT 'Продажі';")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tasks (
            id SERIAL PRIMARY KEY,
            text TEXT NOT NULL,
            deadline TEXT,
            author TEXT DEFAULT 'Продажі',
            status TEXT DEFAULT 'in_progress'
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sales_plans (
            id SERIAL PRIMARY KEY,
            client_id INTEGER NOT NULL,
            planned_amount NUMERIC(12, 2) DEFAULT 0,
            month_name TEXT,
            actual_amount NUMERIC(12, 2) DEFAULT 0,
            payment_date TEXT,
            plan_year INTEGER DEFAULT 2026,
            FOREIGN KEY (client_id) REFERENCES clients (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='sales_plans'")
    existing_sp_columns = [row[0] for row in cursor.fetchall()]
    if 'plan_year' not in existing_sp_columns:
        cursor.execute("ALTER TABLE sales_plans ADD COLUMN plan_year INTEGER DEFAULT 2026;")
    cursor.execute("UPDATE sales_plans SET plan_year = 2026 WHERE plan_year IS NULL;")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS client_invoices (
            id SERIAL PRIMARY KEY,
            client_id INTEGER NOT NULL,
            invoice_number TEXT NOT NULL,
            invoice_date TEXT,
            buyer_name TEXT,
            total_amount NUMERIC(12, 2) DEFAULT 0,
            goods_amount NUMERIC(12, 2) DEFAULT 0,
            shipping_amount NUMERIC(12, 2) DEFAULT 0,
            vat_pct NUMERIC(6, 2) DEFAULT 0,
            currency TEXT DEFAULT 'EUR',
            file_name TEXT,
            note TEXT,
            created_at TEXT,
            FOREIGN KEY (client_id) REFERENCES clients (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS client_invoice_items (
            id SERIAL PRIMARY KEY,
            invoice_id INTEGER NOT NULL,
            client_id INTEGER NOT NULL,
            item_no INTEGER DEFAULT 1,
            article TEXT,
            oem_article TEXT,
            hs_code TEXT,
            description TEXT,
            quantity NUMERIC(12, 2) DEFAULT 1,
            unit_price NUMERIC(12, 2) DEFAULT 0,
            amount NUMERIC(12, 2) DEFAULT 0,
            is_service BOOLEAN DEFAULT FALSE,
            part_group TEXT DEFAULT '',
            FOREIGN KEY (invoice_id) REFERENCES client_invoices (id) ON DELETE CASCADE,
            FOREIGN KEY (client_id) REFERENCES clients (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS lost_demand (
            id SERIAL PRIMARY KEY,
            client_id INTEGER,
            article TEXT NOT NULL,
            title TEXT,
            quantity INTEGER DEFAULT 1,
            status TEXT DEFAULT 'lost',
            note TEXT,
            created_at TEXT,
            in_mayer_catalog TEXT DEFAULT 'Ні',
            price NUMERIC(12, 2) DEFAULT 0,
            price_source TEXT DEFAULT '',
            warehouse_ukraine TEXT DEFAULT 'Ні',
            manufacturer_type TEXT DEFAULT '',
            part_group TEXT DEFAULT '',
            machine_model_part_type TEXT DEFAULT '',
            FOREIGN KEY (client_id) REFERENCES clients (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='lost_demand'")
    existing_ld_columns = [row[0] for row in cursor.fetchall()]
    if 'in_mayer_catalog' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN in_mayer_catalog TEXT DEFAULT 'Ні';")
    if 'price' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN price NUMERIC(12, 2) DEFAULT 0;")
    if 'price_source' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN price_source TEXT DEFAULT '';")
    if 'warehouse_ukraine' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN warehouse_ukraine TEXT DEFAULT 'Ні';")
    if 'manufacturer_type' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN manufacturer_type TEXT DEFAULT '';")
    if 'part_group' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN part_group TEXT DEFAULT '';")
    if 'machine_model_part_type' not in existing_ld_columns:
        cursor.execute("ALTER TABLE lost_demand ADD COLUMN machine_model_part_type TEXT DEFAULT '';")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS email_templates (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            subject TEXT NOT NULL,
            body_html TEXT NOT NULL,
            created_at TEXT
        )
    ''')

    cursor.execute(
        '''
        INSERT INTO email_templates (name, subject, body_html, created_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (name) DO NOTHING
        ''',
        (
            DEFAULT_FARM_TEMPLATE_NAME,
            DEFAULT_FARM_TEMPLATE_SUBJECT,
            DEFAULT_FARM_TEMPLATE_HTML,
            datetime.now().strftime("%Y-%m-%d %H:%M")
        )
    )
    
    conn.commit()
    cursor.close()
    conn.close()

if DATABASE_URL:
    init_db()

@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'GET':
        # Кожен перехід на сторінку входу скидає стару CRM-сесію, щоб завжди вимагати логін і пароль
        session.pop('logged_in', None)
        session.pop('tab_token', None)
        session.pop('last_active', None)
    elif request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        if hmac.compare_digest(username, str(CRM_USERNAME)) and hmac.compare_digest(password, str(CRM_PASSWORD)):
            tab_token = secrets.token_urlsafe(24)
            session.permanent = False
            session['logged_in'] = True
            session['tab_token'] = tab_token
            session['last_active'] = int(time.time())
            return render_template_string(
                '<!DOCTYPE html><html lang="uk"><head><meta charset="utf-8"><title>Вхід...</title>'
                '<script>try{sessionStorage.setItem("crm_tab_token", {{ tok|tojson }});}catch(e){}'
                'window.location.replace({{ target|tojson }});</script></head><body></body></html>',
                tok=tab_token,
                target=url_for('index')
            )
        else:
            error = 'Невірний логін або пароль'
    return render_template('login.html', error=error)

@app.route('/logout')
def logout():
    session.clear()
    return render_template_string(
        '<!DOCTYPE html><html lang="uk"><head><meta charset="utf-8"><title>Вихід...</title>'
        '<script>try{sessionStorage.removeItem("crm_tab_token");sessionStorage.removeItem("crm_admin_tab_token");}catch(e){}'
        'window.location.replace({{ target|tojson }});</script></head><body></body></html>',
        target=url_for('login')
    )

@app.route('/')
@login_required
def index():
    search_query = request.args.get('search', '').strip()
    interest_filter = request.args.get('interest', '').strip()
    country_filter = request.args.get('country', '').strip()
    finance_month_filter = request.args.get('finance_month', '').strip()
    finance_year_filter = request.args.get('finance_year', str(datetime.now().year)).strip()
    if finance_year_filter not in ('2026', '2027', '2028', 'all'):
        finance_year_filter = str(datetime.now().year)
    status_view = request.args.get('status_view', 'active').strip()
    
    conn = get_db_connection()
    
    with conn.cursor() as fix_cursor:
        fix_cursor.execute("""
            UPDATE clients 
            SET country = CASE 
                WHEN LOWER(country) IN ('польша', 'polska', 'poland') THEN 'Польща'
                WHEN LOWER(country) IN ('украина', 'ukraine') THEN 'Україна'
                WHEN LOWER(country) IN ('германия', 'deutschland', 'germany') THEN 'Німеччина'
                WHEN LOWER(country) IN ('словакия', 'slovakia') THEN 'Словаччина'
                WHEN LOWER(country) IN ('чехия', 'czechia', 'czech republic') THEN 'Чехія'
                WHEN LOWER(country) IN ('литва', 'lithuania') THEN 'Литва'
                WHEN LOWER(country) IN ('латвия', 'latvia') THEN 'Латвія'
                WHEN LOWER(country) IN ('эстония', 'estonia') THEN 'Естонія'
                WHEN LOWER(country) IN ('венгрия', 'hungary') THEN 'Угорщина'
                WHEN LOWER(country) IN ('румыния', 'romania') THEN 'Румунія'
                WHEN LOWER(country) IN ('молдова', 'moldova') THEN 'Молдова'
                ELSE country 
            END
            WHERE country IS NOT NULL AND country != '';
        """)
        
        fix_cursor.execute("""
            UPDATE clients 
            SET interest_level = 'не опрацьовано' 
            WHERE id NOT IN (SELECT DISTINCT client_id FROM negotiations);
        """)
        conn.commit()
    
    country_cursor = conn.cursor()
    country_cursor.execute("SELECT DISTINCT country FROM clients WHERE country IS NOT NULL AND country != '' ORDER BY country ASC")
    countries = [row[0] for row in country_cursor.fetchall()]
    country_cursor.close()
    
    stats_cursor = conn.cursor()
    stats_cursor.execute("SELECT COUNT(*) FROM clients WHERE is_active IS NOT FALSE")
    total_clients = stats_cursor.fetchone()[0]
    
    stats_cursor.execute("SELECT interest_level, COUNT(*) FROM clients WHERE is_active IS NOT FALSE GROUP BY interest_level")
    raw_interest = stats_cursor.fetchall()
    
    interest_stats = {'не опрацьовано': 0, 'немає зацікавленості': 0, 'середня зацікавленість': 0, 'зацікавленість': 0}
    for row in raw_interest:
        status = row[0] if row[0] else 'не опрацьовано'
        if status in interest_stats:
            interest_stats[status] = row[1]
            
    stats_cursor.execute("SELECT country, COUNT(*) FROM clients WHERE country IS NOT NULL AND country != '' AND is_active IS NOT FALSE GROUP BY country ORDER BY COUNT(*) DESC")
    country_stats = stats_cursor.fetchall()

    stats_cursor.execute("SELECT buyer_type, COUNT(*) FROM clients WHERE buyer_type IS NOT NULL AND buyer_type != 'не вказано' AND buyer_type != '' AND is_active IS NOT FALSE GROUP BY buyer_type ORDER BY COUNT(*) DESC")
    buyer_type_stats = stats_cursor.fetchall()
    stats_cursor.close()
    
    dict_cursor = conn.cursor(cursor_factory=DictCursor)
    finance_sql = """
        SELECT sp.id, sp.client_id, sp.planned_amount, sp.month_name, sp.actual_amount, sp.payment_date,
               COALESCE(sp.plan_year, 2026) as plan_year,
               c.name as client_name, c.country as client_country
        FROM sales_plans sp
        JOIN clients c ON sp.client_id = c.id
        WHERE 1=1
    """
    finance_params = []
    if finance_year_filter != 'all' and finance_year_filter.isdigit():
        finance_sql += " AND COALESCE(sp.plan_year, 2026) = %s"
        finance_params.append(int(finance_year_filter))
    if finance_month_filter:
        finance_sql += " AND sp.month_name = %s"
        finance_params.append(finance_month_filter)
        
    finance_sql += " ORDER BY COALESCE(sp.plan_year, 2026) DESC, sp.id DESC"
    dict_cursor.execute(finance_sql, finance_params)
    finance_rows = dict_cursor.fetchall()
    
    total_planned = 0
    total_actual = 0
    finance_plans = []
    for row in finance_rows:
        p_amt = float(row['planned_amount'] or 0)
        a_amt = float(row['actual_amount'] or 0)
        total_planned += p_amt
        total_actual += a_amt
        raw_m = (row['month_name'] or '').strip()
        raw_pd = (row['payment_date'] or '').strip()
        finance_plans.append({
            'id': int(row['id']), 'client_id': int(row['client_id']), 'client_name': row['client_name'],
            'country': row['client_country'] if row['client_country'] else '-',
            'planned_amount': round(p_amt, 2),
            'month_name': '' if raw_m == '-' else raw_m,
            'plan_year': int(row['plan_year'] or 2026),
            'actual_amount': round(a_amt, 2),
            'payment_date': '' if raw_pd == '-' else raw_pd
        })
    total_remaining = total_planned - total_actual
    
    dict_cursor.execute("""
        SELECT ld.*, c.name as client_name, COALESCE(NULLIF(c.country, ''), 'Не вказано') as client_country
        FROM lost_demand ld 
        LEFT JOIN clients c ON ld.client_id = c.id 
        ORDER BY ld.id DESC
    """)
    raw_demand = dict_cursor.fetchall()
    lost_demand_list = []
    demand_stats = {
        'total_count': 0,
        'total_qty': 0,
        'total_value': 0.0,
        'in_catalog_count': 0,
        'in_catalog_value': 0.0,
        'not_in_catalog_count': 0,
        'not_in_catalog_value': 0.0
    }
    for d in raw_demand:
        item = dict(d)
        qty_i = int(item.get('quantity') or 0)
        price_f = float(item.get('price') or 0.0)
        in_cat = normalize_yes_no(item.get('in_mayer_catalog'))
        wh_ua = normalize_yes_no(item.get('warehouse_ukraine')) if in_cat == 'Так' else 'Ні'
        price_src = str(item.get('price_source') or '').strip()
        m_type = normalize_manufacturer_type(item.get('manufacturer_type'))
        p_grp = str(item.get('part_group') or '').strip()
        m_model = str(item.get('machine_model_part_type') or '').strip()
        lost_val = round(qty_i * price_f, 2)
        item['quantity'] = qty_i
        item['price'] = round(price_f, 2)
        item['in_mayer_catalog'] = in_cat
        item['warehouse_ukraine'] = wh_ua
        item['price_source'] = price_src
        item['manufacturer_type'] = m_type
        item['part_group'] = p_grp
        item['machine_model_part_type'] = m_model
        item['lost_value'] = lost_val
        lost_demand_list.append(item)

        demand_stats['total_count'] += 1
        demand_stats['total_qty'] += qty_i
        demand_stats['total_value'] = round(demand_stats['total_value'] + lost_val, 2)
        if in_cat == 'Так':
            demand_stats['in_catalog_count'] += 1
            demand_stats['in_catalog_value'] = round(demand_stats['in_catalog_value'] + lost_val, 2)
        else:
            demand_stats['not_in_catalog_count'] += 1
            demand_stats['not_in_catalog_value'] = round(demand_stats['not_in_catalog_value'] + lost_val, 2)

    dict_cursor.execute("""
        SELECT article, title,
               COUNT(*) as request_count,
               SUM(COALESCE(quantity, 0)) as total_qty,
               SUM(COALESCE(quantity, 0) * COALESCE(price, 0)) as total_lost_value,
               MAX(CASE WHEN LOWER(COALESCE(in_mayer_catalog, '')) IN ('так', 'yes', 'true', '1') THEN 'Так' ELSE 'Ні' END) as in_mayer_catalog
        FROM lost_demand
        GROUP BY article, title
        ORDER BY total_lost_value DESC, request_count DESC, total_qty DESC
        LIMIT 10
    """)
    top_demand_raw = dict_cursor.fetchall()
    top_demand = []
    for t in top_demand_raw:
        td = dict(t)
        td['total_lost_value'] = round(float(td.get('total_lost_value') or 0.0), 2)
        top_demand.append(td)

    dict_cursor.execute("SELECT id, name FROM clients WHERE is_active IS NOT FALSE ORDER BY name ASC")
    all_selector_clients = dict_cursor.fetchall()

    dict_cursor.execute("SELECT id, text, deadline, author, status FROM tasks ORDER BY id DESC")
    tasks_raw = dict_cursor.fetchall()
    tasks = [dict(t) for t in tasks_raw]

    cal_cursor = conn.cursor(cursor_factory=DictCursor)
    cal_cursor.execute("SELECT id, name, country, contact_person, phone, next_event_date, next_event_type FROM clients WHERE next_event_date IS NOT NULL AND next_event_date != '' AND is_active IS NOT FALSE")
    all_raw_cal = cal_cursor.fetchall()
    
    clients_js_data = []
    busy_dates = []
    for r in all_raw_cal:
        c_date = str(r['next_event_date'])
        busy_dates.append(c_date)
        clients_js_data.append({
            'id': int(r['id']),
            'name': str(r['name']).replace('"', '\\"').replace("'", "\\'"),
            'country': str(r['country']).replace('"', '\\"').replace("'", "\\'") if r['country'] else '',
            'contact_person': str(r['contact_person']).replace('"', '\\"').replace("'", "\\'") if r['contact_person'] else '',
            'phone': str(r['phone']) if r['phone'] else '',
            'next_event_date': c_date,
            'next_event_type': str(r['next_event_type']) if r['next_event_type'] else ''
        })
    cal_cursor.close()
    
    cursor = conn.cursor(cursor_factory=DictCursor)
    sql = """
        SELECT c.*, 
               (SELECT MAX(n.date)::TEXT FROM negotiations n WHERE n.client_id = c.id) AS last_activity,
               (SELECT n.result FROM negotiations n WHERE n.client_id = c.id ORDER BY n.id DESC LIMIT 1) AS last_activity_text
        FROM clients c 
        WHERE 1=1
    """
    params = []
    
    if status_view == 'active':
        sql += " AND c.is_active IS NOT FALSE"
    elif status_view == 'archived':
        sql += " AND c.is_active IS FALSE"

    if search_query:
        sql += " AND (LOWER(c.name) LIKE LOWER(%s) OR LOWER(c.contact_person) LIKE LOWER(%s) OR LOWER(c.brands) LIKE LOWER(%s) OR LOWER(c.country) LIKE LOWER(%s) OR LOWER(c.buyer_type) LIKE LOWER(%s) OR LOWER(c.acquisition_channel) LIKE LOWER(%s) OR LOWER(c.aftermarket_companies) LIKE LOWER(%s) OR LOWER(c.promo_offer_brand) LIKE LOWER(%s) OR LOWER(c.promo_offer_part) LIKE LOWER(%s))"
        params.extend([f"%{search_query}%"] * 9)
        
    if interest_filter:
        sql += " AND c.interest_level = %s"
        params.append(interest_filter)
        
    if country_filter:
        sql += " AND c.country = %s"
        params.append(country_filter)
        
    today_str = datetime.now().strftime("%Y-%m-%d")
    sql += f" ORDER BY (CASE WHEN c.next_event_date = '{today_str}' THEN 0 ELSE 1 END), (CASE WHEN (SELECT MAX(n.date) FROM negotiations n WHERE n.client_id = c.id) IS NULL THEN 1 ELSE 0 END), (SELECT MAX(n.date) FROM negotiations n WHERE n.client_id = c.id) DESC, c.name ASC"
    
    abc_map, _, _ = calculate_clients_abc(conn, metric='actual')

    dict_cursor.execute("""
        SELECT sp.id, sp.client_id, sp.month_name, COALESCE(sp.plan_year, 2026) as plan_year,
               sp.planned_amount, sp.actual_amount
        FROM sales_plans sp
    """)
    abc_sales_data = [
        {
            'id': int(r['id']),
            'client_id': int(r['client_id']),
            'month_name': r['month_name'] or '',
            'plan_year': int(r['plan_year'] or 2026),
            'planned_amount': float(r['planned_amount'] or 0),
            'actual_amount': float(r['actual_amount'] or 0)
        }
        for r in dict_cursor.fetchall()
    ]

    dict_cursor.execute("""
        SELECT ci.id, ci.client_id, ci.invoice_number, ci.invoice_date,
               ci.total_amount, ci.goods_amount, ci.shipping_amount, ci.file_name, ci.note,
               c.name AS client_name, COALESCE(NULLIF(c.country, ''), 'Не вказано') AS client_country,
               (SELECT COUNT(*) FROM client_invoice_items cii WHERE cii.invoice_id = ci.id AND cii.is_service IS NOT TRUE) AS items_count
        FROM client_invoices ci
        JOIN clients c ON ci.client_id = c.id
        ORDER BY ci.invoice_date DESC, ci.id DESC
    """)
    invoices_report_data = [
        {
            'id': int(r['id']),
            'client_id': int(r['client_id']),
            'client_name': r['client_name'] or '',
            'country': r['client_country'] or 'Не вказано',
            'invoice_number': r['invoice_number'] or '',
            'invoice_date': str(r['invoice_date'] or ''),
            'total_amount': round(float(r['total_amount'] or 0), 2),
            'goods_amount': round(float(r['goods_amount'] or 0), 2),
            'shipping_amount': round(float(r['shipping_amount'] or 0), 2),
            'items_count': int(r['items_count'] or 0),
            'file_name': r['file_name'] or '',
            'note': r['note'] or ''
        }
        for r in dict_cursor.fetchall()
    ]

    lost_demand_report_data = [
        {
            'id': int(item['id']),
            'date': str(item.get('created_at') or '')[:10],
            'article': item.get('article') or '',
            'title': item.get('title') or '',
            'quantity': int(item.get('quantity') or 0),
            'in_mayer_catalog': item.get('in_mayer_catalog') or 'Ні',
            'warehouse_ukraine': item.get('warehouse_ukraine') or 'Ні',
            'price': float(item.get('price') or 0),
            'price_source': item.get('price_source') or '',
            'manufacturer_type': item.get('manufacturer_type') or '',
            'part_group': item.get('part_group') or '',
            'machine_model_part_type': item.get('machine_model_part_type') or '',
            'lost_value': float(item.get('lost_value') or 0),
            'client_id': int(item['client_id']) if item.get('client_id') else None,
            'client_name': item.get('client_name') or 'Без клієнта',
            'country': item.get('client_country') or 'Не вказано'
        }
        for item in lost_demand_list
    ]

    dict_cursor.execute("""
        SELECT id, name, country, buyer_type, acquisition_channel, interest_level, deal_stage, brands, is_active, manual_abc, manual_deals_count
        FROM clients
        ORDER BY name ASC
    """)
    abc_clients_base = [
        {
            'id': int(r['id']),
            'name': r['name'] or '',
            'country': r['country'] or '-',
            'buyer_type': r['buyer_type'] or 'не вказано',
            'acquisition_channel': r['acquisition_channel'] or '',
            'interest_level': r['interest_level'] or 'не опрацьовано',
            'deal_stage': r['deal_stage'] or 'none',
            'brands': r['brands'] or '',
            'is_active': r['is_active'] if r['is_active'] is not None else True,
            'manual_abc': (r['manual_abc'] or '').strip().upper() if r['manual_abc'] else '',
            'manual_deals_count': int(r['manual_deals_count']) if r['manual_deals_count'] is not None else None
        }
        for r in dict_cursor.fetchall()
    ]

    cursor.execute(sql, params)
    raw_clients = cursor.fetchall()
    
    clients = []
    for row in raw_clients:
        clients.append({
            'id': int(row['id']),
            'name': row['name'] if row['name'] else '',
            'country': row['country'] if row['country'] else '',
            'address': row['address'] if row['address'] else '',
            'contact_person': row['contact_person'] if row['contact_person'] else '',
            'position': row['position'] if row['position'] else '',
            'phone': row['phone'] if row['phone'] else '',
            'email': row['email'] if row['email'] else '',
            'website': row['website'] if row['website'] else '',
            'buyer_type': row['buyer_type'] if row['buyer_type'] else 'не вказано',
            'acquisition_channel': row['acquisition_channel'] if 'acquisition_channel' in row and row['acquisition_channel'] else '',
            'created_at': str(row['created_at']) if 'created_at' in row and row['created_at'] else '',
            'brands': row['brands'] if row['brands'] else '-',
            'aftermarket_companies': row['aftermarket_companies'] if row['aftermarket_companies'] else '',
            'interest_level': row['interest_level'] if row['interest_level'] else 'не опрацьовано',
            'deal_stage': row['deal_stage'] if row['deal_stage'] else 'none',
            'last_activity': row['last_activity'] if row['last_activity'] else '',
            'last_activity_text': row['last_activity_text'] if row['last_activity_text'] else '',
            'next_event_date': str(row['next_event_date']) if row['next_event_date'] else '',
            'next_event_type': str(row['next_event_type']) if row['next_event_type'] else '',
            'mayer_reg': row['mayer_reg'] if row['mayer_reg'] else 'Ні',
            'eima_meeting': row['eima_meeting'] if 'eima_meeting' in row and row['eima_meeting'] else '',
            'promo_offer_brand': row['promo_offer_brand'] if 'promo_offer_brand' in row and row['promo_offer_brand'] else '',
            'promo_offer_part': row['promo_offer_part'] if 'promo_offer_part' in row and row['promo_offer_part'] else '',
            'is_active': row['is_active'] if row['is_active'] is not None else True,
            'deactivation_reason': row['deactivation_reason'] if row['deactivation_reason'] else '',
            'abc_auto': abc_map.get(int(row['id']), {}).get('category', 'none'),
            'abc_manual': (row['manual_abc'] or '').strip().upper() if 'manual_abc' in row and row['manual_abc'] else '',
            'actual_revenue': abc_map.get(int(row['id']), {}).get('amount', 0.0)
        })
    cursor.close()
    dict_cursor.close()
    conn.close()
    
    json_clients = json.dumps(clients_js_data, ensure_ascii=False)
    json_busy_dates = json.dumps(busy_dates, ensure_ascii=False)
    
    return render_template(
        'index.html', 
        clients=clients, 
        countries=countries, 
        all_selector_clients=all_selector_clients,
        search_query=search_query, 
        interest_filter=interest_filter,
        country_filter=country_filter,
        finance_month_filter=finance_month_filter,
        finance_year_filter=finance_year_filter,
        status_view=status_view,
        total_clients=total_clients,
        interest_stats=interest_stats,
        country_stats=country_stats,
        buyer_type_stats=buyer_type_stats,
        finance_plans=finance_plans, 
        total_planned=total_planned, 
        total_actual=total_actual, 
        total_remaining=total_remaining,
        json_clients=json_clients,
        json_busy_dates=json_busy_dates,
        today_date=today_str,
        tasks=tasks,
        json_tasks=json.dumps(tasks, ensure_ascii=False),
        lost_demand_list=lost_demand_list,
        top_demand=top_demand,
        demand_stats=demand_stats,
        part_groups_presets=LOST_DEMAND_PART_GROUPS,
        json_abc_sales=json.dumps(abc_sales_data, ensure_ascii=False),
        json_abc_clients=json.dumps(abc_clients_base, ensure_ascii=False),
        json_lost_demand_report=json.dumps(lost_demand_report_data, ensure_ascii=False),
        json_invoices_report=json.dumps(invoices_report_data, ensure_ascii=False)
    )

@app.route('/import_clients_excel', methods=['POST'])
@login_required
def import_clients_excel():
    file = request.files.get('excel_file')
    default_country = request.form.get('default_country', '').strip()
    default_buyer_type = request.form.get('default_buyer_type', 'фермерське господарство').strip()
    default_channel = request.form.get('default_channel', '').strip()
    force_buyer_type = request.form.get('force_buyer_type') == 'on'

    if not file or file.filename == '':
        return redirect(url_for('index'))

    def clean_val(val):
        if pd.isna(val):
            return ''
        s = str(val).strip()
        if s.lower() == 'nan':
            return ''
        if s.endswith('.0') and s[:-2].replace('-', '').isdigit():
            s = s[:-2]
        return s

    try:
        df_named = pd.read_excel(file, dtype=str)
        cols = [str(c).strip() for c in df_named.columns]

        conn = get_db_connection()
        cursor = conn.cursor()
        current_date = datetime.now().strftime("%Y-%m-%d %H:%M")
        today_date_only = datetime.now().strftime("%Y-%m-%d")

        # Варіант 1: структурований Excel із заголовками (як "Фермерські господарства від реклами.xlsx")
        if 'Назва компанії' in cols:
            df_named.columns = cols
            for _, row in df_named.iterrows():
                name = clean_val(row.get('Назва компанії', ''))
                email_val = clean_val(row.get('Email 1', ''))
                if not name and not email_val:
                    continue
                if not name:
                    name = email_val

                country = clean_val(row.get('Країна', '')) or default_country
                address = clean_val(row.get('Адреса', ''))
                website = clean_val(row.get('Веб-сайт', ''))
                contact_person = clean_val(row.get('Контактна особа 1', ''))
                position = clean_val(row.get('Посада 1', ''))
                phone = clean_val(row.get('Телефон 1', ''))
                whatsapp_1 = clean_val(row.get('WhatsApp 1', ''))

                contact_person_2 = clean_val(row.get('Контактна особа 2', ''))
                position_2 = clean_val(row.get('Посада 2', ''))
                phone_2 = clean_val(row.get('Телефон 2', ''))
                whatsapp_2 = clean_val(row.get('WhatsApp 2', ''))
                email_2 = clean_val(row.get('Email 2', ''))

                nip = clean_val(row.get('NIP / TAX ID', ''))
                interest_level = clean_val(row.get('Зацікавленість', '')) or 'не опрацьовано'
                file_buyer_type = clean_val(row.get('Тип покупця', ''))
                buyer_type = default_buyer_type if (force_buyer_type or not file_buyer_type) else file_buyer_type

                # Перевірка на дублікат за назвою або Email
                if email_val:
                    cursor.execute(
                        "SELECT id FROM clients WHERE LOWER(name) = LOWER(%s) OR LOWER(email) = LOWER(%s) OR LOWER(email_2) = LOWER(%s)",
                        (name, email_val, email_val)
                    )
                else:
                    cursor.execute("SELECT id FROM clients WHERE LOWER(name) = LOWER(%s)", (name,))

                if cursor.fetchone():
                    continue

                cursor.execute("""
                    INSERT INTO clients (
                        name, country, address, website, buyer_type, acquisition_channel,
                        contact_person, position, phone, whatsapp_1, email,
                        contact_person_2, position_2, phone_2, whatsapp_2, email_2,
                        interest_level, deal_stage, mayer_reg, is_active, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'none', 'Ні', TRUE, %s)
                    RETURNING id
                """, (
                    name, country, address, website, buyer_type, default_channel,
                    contact_person, position, phone, whatsapp_1, email_val,
                    contact_person_2, position_2, phone_2, whatsapp_2, email_2,
                    interest_level, today_date_only
                ))
                new_client_id = cursor.fetchone()[0]

                note_parts = [f"📋 [ІМПОРТ З EXCEL]: Файл «{file.filename}»"]
                if nip:
                    note_parts.append(f"NIP / TAX ID: {nip}")
                cursor.execute(
                    "INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)",
                    (new_client_id, current_date, " | ".join(note_parts), 'CEO')
                )

        # Варіант 2: старий простий формат без заголовків
        else:
            file.seek(0)
            df = pd.read_excel(file, header=None)
            first_row_str = " ".join(df.iloc[0].astype(str).tolist()).lower()
            if 'назва' in first_row_str or 'компания' in first_row_str or 'name' in first_row_str or '№' in first_row_str:
                df = df.iloc[1:]

            for _, row in df.iterrows():
                vals = [clean_val(x) for x in row.tolist()]
                if not vals or not any(vals):
                    continue

                if len(vals) >= 7 and vals[0].isdigit():
                    name, brands, website, contact_person, email_val = vals[1], vals[2], vals[3], vals[4], vals[5]
                    phone = '+' + vals[6] if vals[6] and not vals[6].startswith('+') else vals[6]
                    comment = vals[7] if len(vals) > 7 else ''
                else:
                    name = vals[0]
                    brands = vals[1] if len(vals) > 1 else ''
                    website = vals[2] if len(vals) > 2 else ''
                    contact_person = vals[3] if len(vals) > 3 else ''
                    email_val = vals[4] if len(vals) > 4 else ''
                    phone = '+' + vals[5] if len(vals) > 5 and vals[5] and not vals[5].startswith('+') else (vals[5] if len(vals) > 5 else '')
                    comment = vals[6] if len(vals) > 6 else ''

                if not name or name.lower() in ['назва', 'компанія', 'nan']:
                    continue

                cursor.execute("SELECT id FROM clients WHERE LOWER(name) = LOWER(%s)", (name,))
                if not cursor.fetchone():
                    cursor.execute("""
                        INSERT INTO clients (
                            name, country, website, buyer_type, acquisition_channel, brands,
                            contact_person, phone, email, interest_level,
                            deal_stage, mayer_reg, is_active, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'не опрацьовано', 'none', 'Ні', TRUE, %s)
                        RETURNING id
                    """, (
                        name, default_country, website, default_buyer_type, default_channel,
                        brands, contact_person, phone, email_val, today_date_only
                    ))
                    new_client_id = cursor.fetchone()[0]
                    if comment:
                        cursor.execute(
                            "INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)",
                            (new_client_id, current_date, f"📋 [ІМПОРТ З БАЗИ]: {comment}", 'CEO')
                        )

        conn.commit()
        cursor.close()
        conn.close()

    except Exception as e:
        print(f"❌ Помилка імпорту клієнтів: {e}")

    return redirect(url_for('index'))

@app.route('/toggle_client_status/<int:client_id>', methods=['POST'])
@login_required
def toggle_client_status(client_id):
    action = request.form.get('action')
    reason = request.form.get('reason', '').strip()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    current_date = datetime.now().strftime("%Y-%m-%d %H:%M")
    
    if action == 'deactivate':
        cursor.execute("UPDATE clients SET is_active = FALSE, deactivation_reason = %s WHERE id = %s", (reason, client_id))
        log_text = f"⛔ [ДЕАКТИВАЦІЯ ЛІДА] Клієнта переведено в архів. Причина: {reason or 'Не вказано'}"
        cursor.execute("INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)", (client_id, current_date, log_text, 'CEO'))
    else:
        cursor.execute("UPDATE clients SET is_active = TRUE, deactivation_reason = NULL WHERE id = %s", (client_id,))
        log_text = "🟢 [АКТИВАЦІЯ ЛІДА] Клієнта відновлено з архіву в активну базу."
        cursor.execute("INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)", (client_id, current_date, log_text, 'CEO'))
        
    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('client_detail', client_id=client_id))

@app.route('/refuse_deal/<int:client_id>', methods=['POST'])
@login_required
def refuse_deal(client_id):
    reason = request.form.get('reason', '').strip()
    author = request.form.get('author', 'Продажі').strip() or 'Продажі'
    
    if reason:
        conn = get_db_connection()
        cursor = conn.cursor()
        current_date = datetime.now().strftime("%Y-%m-%d %H:%M")
        
        cursor.execute(
            "UPDATE clients SET deal_stage = 'refused' WHERE id = %s",
            (client_id,)
        )
        
        log_text = f"❌ [ВІДМОВА ВІД УГОДИ] Причина: {reason}"
        cursor.execute(
            "INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)",
            (client_id, current_date, log_text, author)
        )
        
        conn.commit()
        cursor.close()
        conn.close()
        
    return redirect(url_for('client_detail', client_id=client_id))

@app.route('/detect_brands_ai/<int:client_id>', methods=['POST'])
@login_required
def detect_brands_ai(client_id):
    if not GEMINI_API_KEY:
        return jsonify({'success': False, 'message': 'Змінна GEMINI_API_KEY не налаштована в Render!'})
        
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=DictCursor)
    cursor.execute("SELECT id, name, website, brands, aftermarket_companies FROM clients WHERE id = %s", (client_id,))
    client = cursor.fetchone()
    
    if not client or not client['website']:
        cursor.close()
        conn.close()
        return jsonify({'success': False, 'message': 'У клієнта відсутній веб-сайт для аналізу!'})
        
    client_name = client['name']
    site_url = client['website'].strip()
    if not site_url.startswith('http'):
        site_url = "http://" + site_url

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
    }
    extracted_text = ""
    
    try:
        page_res = requests.get(site_url, headers=headers, timeout=8, verify=False)
        if page_res.status_code == 200:
            soup = BeautifulSoup(page_res.text, 'html.parser')
            alts = [img.get('alt', '') for img in soup.find_all('img') if img.get('alt')]
            titles = [a.get('title', '') for a in soup.find_all('a') if a.get('title')]
            meta_brand_text = " ".join(alts + titles)

            for element in soup(["script", "style", "svg", "noscript"]):
                element.extract()
                
            raw_page_text = soup.get_text(separator=' ', strip=True)
            extracted_text = f"{meta_brand_text} {raw_page_text}"[:40000]
    except Exception as e:
        print(f"Помилка завантаження HTML {site_url}: {e}")

    prompt = f"""
    Проаналізуй наведений нижче контент сайту/магазину запчастин '{client_name}' ({site_url}):

    --- КОНТЕНТ САЙТУ ТА КАТАЛОГУ ---
    {extracted_text if extracted_text else "Текст сайту недоступний, використовуй точні знання про асортимент компанії " + client_name}
    --- КІНЕЦЬ КОНТЕНТУ ---

    Завдання 1: Визнач наявність запчастин або техніки до наступних брендів (враховуй різні форми написання та популярні агрегати):
    - Vaderstad (враховуй: Vaderstad, Väderstad, Rapid, Carrier, TopDown, Tempo)
    - Gaspardo (враховуй: Gaspardo, Maschio Gaspardo)
    - Horsch (враховуй: Horsch, Pronto, Joker, Terrano, Tiger, Maestro)
    - Kverneland (враховуй: Kverneland, Accord, Rau, Qualidisc, Exacta)
    - Pottinger (враховуй: Pottinger, Pöttinger, Terradisc, Synkro, Lion, Aerosem)

    Завдання 2: Визнач співпрацю з відомими aftermarket операторами / виробниками замінників:
    - Granit Parts (враховуй: Granit, Granit Parts, Granit-Parts)
    - Kramp
    - Industriehof (враховуй: Industriehof Scherenbostel)
    - Bepco
    - Bellota
    - Frank Walz (враховуй: Frank Walz, Frank Original)
    - Molbro
    - Waryński (враховуй: Waryński, Warynski)
    - Premium Parts

    Вимоги до результату:
    Поверни ВИКЛЮЧНО JSON-об'єкт строго у такому форматі:
    {{
        "brands": ["Vaderstad", "Gaspardo", "Kverneland"],
        "aftermarket": ["Granit Parts", "Kramp", "Waryński"]
    }}
    Дозволені значення для brands: "Vaderstad", "Gaspardo", "Horsch", "Kverneland", "Pottinger".
    Дозволені значення для aftermarket: "Granit Parts", "Kramp", "Industriehof", "Bepco", "Bellota", "Frank Walz", "Molbro", "Waryński", "Premium Parts".
    Без markdown (без ```), без лапок на початку/кінці і без жодних додаткових пояснень.
    """
    
    try:
        host = "generativelanguage.googleapis.com"
        model_path = "v1beta/models/gemini-3.6-flash:generateContent"
        url = "https://" + host + "/" + model_path + "?key=" + str(GEMINI_API_KEY).strip()
        
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.0}
        }
        
        res = requests.post(url, json=payload, timeout=15)
        res_data = res.json()
        
        if 'error' in res_data:
            cursor.close()
            conn.close()
            return jsonify({'success': False, 'message': f"Помилка API: {res_data['error'].get('message')}"})
            
        raw_text = res_data['candidates'][0]['content']['parts'][0]['text']
        raw_text = raw_text.replace('```json', '').replace('```', '').strip()
        result_data = json.loads(raw_text)
        
        detected_brands = result_data.get('brands', [])
        detected_aftermarket = result_data.get('aftermarket', [])
        
        final_brands_str = ", ".join(sorted(detected_brands)) if detected_brands else "-"
        
        current_aftermarket = [a.strip() for a in (client['aftermarket_companies'] or '').split(',') if a.strip() and a.strip() != '-']
        final_aftermarket_set = set(current_aftermarket + detected_aftermarket)
        final_aftermarket_str = ", ".join(sorted(final_aftermarket_set)) if final_aftermarket_set else "-"
        
        cursor.execute("UPDATE clients SET brands = %s, aftermarket_companies = %s WHERE id = %s", 
                       (final_brands_str, final_aftermarket_str, client_id))
        conn.commit()
        cursor.close()
        conn.close()
        
        msg_parts = []
        if detected_brands:
            msg_parts.append(f"Бренди: {', '.join(detected_brands)}")
        if detected_aftermarket:
            msg_parts.append(f"Aftermarket: {', '.join(detected_aftermarket)}")
            
        return jsonify({
            'success': True,
            'brands': detected_brands,
            'aftermarket': list(final_aftermarket_set),
            'detected_aftermarket': detected_aftermarket,
            'message': f"ШІ оновив дані: {'; '.join(msg_parts) if msg_parts else 'жодного зі списку не знайдено'}"
        })
        
    except Exception as e:
        cursor.close()
        conn.close()
        return jsonify({'success': False, 'message': f"Помилка аналізу: {str(e)}"})

@app.route('/add_lost_demand', methods=['POST'])
@login_required
def add_lost_demand():
    client_id = request.form.get('client_id', '').strip()
    article = request.form.get('article', '').strip()
    title = request.form.get('title', '').strip()
    quantity = request.form.get('quantity', 1)
    status = request.form.get('status', 'lost').strip() or 'lost'
    note = request.form.get('note', '').strip()
    in_mayer_catalog = normalize_yes_no(request.form.get('in_mayer_catalog', 'Ні'))
    warehouse_ukraine = normalize_yes_no(request.form.get('warehouse_ukraine', 'Ні')) if in_mayer_catalog == 'Так' else 'Ні'
    price_val = parse_float_safe(request.form.get('price', 0), 0.0)
    price_source = resolve_price_source(
        request.form.get('price_source', ''),
        request.form.get('price_source_custom', '')
    )
    manufacturer_type = normalize_manufacturer_type(request.form.get('manufacturer_type', ''))
    part_group = resolve_part_group(
        request.form.get('part_group', ''),
        request.form.get('part_group_custom', '')
    )
    machine_model_part_type = request.form.get('machine_model_part_type', '').strip()[:300]
    redirect_to = request.form.get('redirect_to', '').strip()
    
    try:
        qty_val = max(1, int(quantity))
    except Exception:
        qty_val = 1

    if article:
        conn = get_db_connection()
        cursor = conn.cursor()
        created_at = datetime.now().strftime("%Y-%m-%d %H:%M")
        
        cursor.execute(
            """INSERT INTO lost_demand (client_id, article, title, quantity, status, note, created_at, in_mayer_catalog, price, price_source, warehouse_ukraine, manufacturer_type, part_group, machine_model_part_type)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (int(client_id) if client_id.isdigit() else None, article, title, qty_val, status, note, created_at, in_mayer_catalog, price_val, price_source, warehouse_ukraine, manufacturer_type, part_group, machine_model_part_type)
        )
        conn.commit()
        cursor.close()
        conn.close()

    if redirect_to == 'demand':
        return redirect(url_for('index', tab='demand'))
    if client_id and client_id.isdigit():
        return redirect(url_for('client_detail', client_id=int(client_id)))
    return redirect(url_for('index', tab='demand'))


@app.route('/edit_lost_demand/<int:demand_id>', methods=['POST'])
@login_required
def edit_lost_demand(demand_id):
    client_id = request.form.get('client_id', '').strip()
    redirect_to = request.form.get('redirect_to', '').strip()
    article = request.form.get('article', '').strip()
    title = request.form.get('title', '').strip()
    quantity = request.form.get('quantity', 1)
    note = request.form.get('note', '').strip()
    in_mayer_catalog = normalize_yes_no(request.form.get('in_mayer_catalog', 'Ні'))
    warehouse_ukraine = normalize_yes_no(request.form.get('warehouse_ukraine', 'Ні')) if in_mayer_catalog == 'Так' else 'Ні'
    price_val = parse_float_safe(request.form.get('price', 0), 0.0)
    price_source = resolve_price_source(
        request.form.get('price_source', ''),
        request.form.get('price_source_custom', '')
    )
    manufacturer_type = normalize_manufacturer_type(request.form.get('manufacturer_type', ''))
    part_group = resolve_part_group(
        request.form.get('part_group', ''),
        request.form.get('part_group_custom', '')
    )
    machine_model_part_type = request.form.get('machine_model_part_type', '').strip()[:300]

    try:
        qty_val = max(1, int(quantity))
    except Exception:
        qty_val = 1

    if article:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """UPDATE lost_demand
               SET article = %s, title = %s, quantity = %s, note = %s,
                   in_mayer_catalog = %s, price = %s, price_source = %s, warehouse_ukraine = %s,
                   manufacturer_type = %s, part_group = %s, machine_model_part_type = %s
               WHERE id = %s""",
            (article, title, qty_val, note, in_mayer_catalog, price_val, price_source, warehouse_ukraine,
             manufacturer_type, part_group, machine_model_part_type, demand_id)
        )
        conn.commit()
        cursor.close()
        conn.close()

    if redirect_to == 'client' and client_id and client_id.isdigit():
        return redirect(url_for('client_detail', client_id=int(client_id)))
    return redirect(url_for('index', tab='demand'))


@app.route('/toggle_lost_demand_catalog/<int:demand_id>', methods=['POST'])
@login_required
def toggle_lost_demand_catalog(demand_id):
    data = request.get_json(silent=True) or {}
    new_val = normalize_yes_no(data.get('in_mayer_catalog', ''))
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        if new_val == 'Ні':
            cursor.execute(
                "UPDATE lost_demand SET in_mayer_catalog = %s, warehouse_ukraine = 'Ні' WHERE id = %s",
                (new_val, demand_id)
            )
            wh_val = 'Ні'
        else:
            cursor.execute(
                "UPDATE lost_demand SET in_mayer_catalog = %s WHERE id = %s RETURNING warehouse_ukraine",
                (new_val, demand_id)
            )
            row = cursor.fetchone()
            wh_val = normalize_yes_no(row[0]) if row else 'Ні'
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'id': demand_id, 'in_mayer_catalog': new_val, 'warehouse_ukraine': wh_val})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/toggle_lost_demand_warehouse/<int:demand_id>', methods=['POST'])
@login_required
def toggle_lost_demand_warehouse(demand_id):
    data = request.get_json(silent=True) or {}
    new_val = normalize_yes_no(data.get('warehouse_ukraine', ''))
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE lost_demand SET warehouse_ukraine = %s WHERE id = %s AND LOWER(COALESCE(in_mayer_catalog, '')) IN ('так', 'yes', 'true', '1')",
            (new_val, demand_id)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'id': demand_id, 'warehouse_ukraine': new_val})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/update_lost_demand_price_source/<int:demand_id>', methods=['POST'])
@login_required
def update_lost_demand_price_source(demand_id):
    data = request.get_json(silent=True) or {}
    new_source = str(data.get('price_source', '') or '').strip()[:120]
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE lost_demand SET price_source = %s WHERE id = %s",
            (new_source, demand_id)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'id': demand_id, 'price_source': new_source})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/update_lost_demand_manufacturer/<int:demand_id>', methods=['POST'])
@login_required
def update_lost_demand_manufacturer(demand_id):
    data = request.get_json(silent=True) or {}
    new_type = normalize_manufacturer_type(data.get('manufacturer_type', ''))
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE lost_demand SET manufacturer_type = %s WHERE id = %s",
            (new_type, demand_id)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'id': demand_id, 'manufacturer_type': new_type})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/update_lost_demand_part_group/<int:demand_id>', methods=['POST'])
@login_required
def update_lost_demand_part_group(demand_id):
    data = request.get_json(silent=True) or {}
    new_group = str(data.get('part_group', '') or '').strip()[:180]
    if new_group in ('-', '—'):
        new_group = ''
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE lost_demand SET part_group = %s WHERE id = %s",
            (new_group, demand_id)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'id': demand_id, 'part_group': new_group})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/update_lost_demand_machine_model/<int:demand_id>', methods=['POST'])
@login_required
def update_lost_demand_machine_model(demand_id):
    data = request.get_json(silent=True) or {}
    new_val = str(data.get('machine_model_part_type', '') or '').strip()[:300]
    if new_val in ('-', '—'):
        new_val = ''
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE lost_demand SET machine_model_part_type = %s WHERE id = %s",
            (new_val, demand_id)
        )
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'id': demand_id, 'machine_model_part_type': new_val})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/delete_lost_demand/<int:demand_id>', methods=['POST'])
@login_required
def delete_lost_demand(demand_id):
    client_id = request.form.get('client_id')
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM lost_demand WHERE id = %s", (demand_id,))
    conn.commit()
    cursor.close()
    conn.close()
    
    if client_id:
        return redirect(url_for('client_detail', client_id=client_id))
    return redirect(url_for('index', tab='demand'))


@app.route('/export_lost_demand_excel')
@login_required
def export_lost_demand_excel():
    export_mode = request.args.get('mode', 'journal').strip().lower()
    search_q = request.args.get('search', '').strip().lower()
    in_catalog_filter = request.args.get('in_catalog', '').strip()
    warehouse_filter = request.args.get('warehouse_ukraine', '').strip()
    price_source_filter = request.args.get('price_source', '').strip()
    manufacturer_filter = request.args.get('manufacturer_type', '').strip()
    part_group_filter = request.args.get('part_group', '').strip()

    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=DictCursor)
    cur.execute("""
        SELECT ld.*, c.name AS client_name
        FROM lost_demand ld
        LEFT JOIN clients c ON ld.client_id = c.id
        ORDER BY ld.id DESC
    """)
    raw_rows = cur.fetchall()
    cur.close()
    conn.close()

    standard_sources = {'MAYER PRO', 'Granit Parts', 'Kramp'}
    standard_groups = set(LOST_DEMAND_PART_GROUPS)

    filtered = []
    for r in raw_rows:
        in_cat = normalize_yes_no(r.get('in_mayer_catalog'))
        wh_ua = normalize_yes_no(r.get('warehouse_ukraine')) if in_cat == 'Так' else ''
        price_src = str(r.get('price_source') or '').strip()
        m_type = normalize_manufacturer_type(r.get('manufacturer_type'))
        p_grp = str(r.get('part_group') or '').strip()
        m_model = str(r.get('machine_model_part_type') or '').strip()
        qty_i = int(r.get('quantity') or 0)
        price_f = round(float(r.get('price') or 0.0), 2)
        lost_val = round(qty_i * price_f, 2)

        if in_catalog_filter and in_cat != in_catalog_filter:
            continue
        if warehouse_filter:
            if in_cat != 'Так' or wh_ua != warehouse_filter:
                continue
        if price_source_filter:
            if price_source_filter == '__none__':
                if price_src != '':
                    continue
            elif price_source_filter == '__custom__':
                if not price_src or price_src in standard_sources:
                    continue
            else:
                if price_src != price_source_filter:
                    continue
        if manufacturer_filter:
            if manufacturer_filter == '__none__':
                if m_type != '':
                    continue
            else:
                if m_type != manufacturer_filter:
                    continue
        if part_group_filter:
            if part_group_filter == '__none__':
                if p_grp != '':
                    continue
            elif part_group_filter == '__custom__':
                if not p_grp or p_grp in standard_groups:
                    continue
            else:
                if p_grp != part_group_filter:
                    continue
        if search_q:
            haystack = f"{r.get('article') or ''} {r.get('title') or ''} {r.get('client_name') or ''} {r.get('note') or ''} {price_src} {m_type} {p_grp} {m_model}".lower()
            if search_q not in haystack:
                continue

        filtered.append({
            'created_at': r.get('created_at') or '',
            'article': r.get('article') or '',
            'title': r.get('title') or '',
            'client_name': r.get('client_name') or '-',
            'quantity': qty_i,
            'in_mayer_catalog': in_cat,
            'warehouse_ukraine': wh_ua if in_cat == 'Так' else '—',
            'price': price_f,
            'price_source': price_src or '—',
            'manufacturer_type': m_type or '—',
            'lost_value': lost_val,
            'note': r.get('note') or '',
            'part_group': p_grp,
            'machine_model_part_type': m_model
        })

    if export_mode == 'top10':
        top_buckets = {}
        for item in filtered:
            key = (item['article'], item['title'])
            b = top_buckets.setdefault(key, {
                'article': item['article'],
                'title': item['title'],
                'request_count': 0,
                'total_qty': 0,
                'total_lost_value': 0.0,
                'in_mayer_catalog': 'Ні',
                'warehouse_ukraine': 'Ні',
                'part_group': '',
                'machine_model_part_type': ''
            })
            b['request_count'] += 1
            b['total_qty'] += item['quantity']
            b['total_lost_value'] = round(b['total_lost_value'] + item['lost_value'], 2)
            if item['in_mayer_catalog'] == 'Так':
                b['in_mayer_catalog'] = 'Так'
                if item['warehouse_ukraine'] == 'Так':
                    b['warehouse_ukraine'] = 'Так'
            if not b['part_group'] and item['part_group']:
                b['part_group'] = item['part_group']
            if not b['machine_model_part_type'] and item['machine_model_part_type']:
                b['machine_model_part_type'] = item['machine_model_part_type']

        top10_rows = sorted(
            top_buckets.values(),
            key=lambda x: (-x['total_lost_value'], -x['request_count'], -x['total_qty'], (x['article'] or '').lower())
        )[:10]
        top10_total_val = round(sum(x['total_lost_value'] for x in top10_rows), 2)

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            wb = writer.book
            ws_top = wb.create_sheet(title='ТОП-10 упущеної вигоди')
            if 'Sheet' in wb.sheetnames:
                del wb['Sheet']

            ws_top.append([
                '№', 'Артикул / OEM', 'Бренд / Назва', 'Каталог MAYER',
                'Склад Україна', 'Група запчастин', 'Моделі техніки та тип деталі',
                'Запитів', 'Загальна к-сть, шт.', 'Упущена вигода, EUR', 'Частка від ТОП-10, %'
            ])
            for idx, item in enumerate(top10_rows, start=1):
                wh_display = item['warehouse_ukraine'] if item['in_mayer_catalog'] == 'Так' else '—'
                share_pct = round(item['total_lost_value'] / top10_total_val * 100.0, 1) if top10_total_val > 0 else 0.0
                ws_top.append([
                    idx,
                    item['article'],
                    item['title'] or 'Без назви',
                    item['in_mayer_catalog'],
                    wh_display,
                    item['part_group'] or '—',
                    item['machine_model_part_type'] or '—',
                    item['request_count'],
                    item['total_qty'],
                    item['total_lost_value'],
                    share_pct
                ])

            total_row_idx = None
            if top10_rows:
                last_r = len(top10_rows) + 1
                total_row_idx = last_r + 1
                ws_top.append([
                    '', 'РАЗОМ (ТОП-10)', f'Артикулів: {len(top10_rows)}', '', '', '', '',
                    f'=SUM(H2:H{last_r})',
                    f'=SUM(I2:I{last_r})',
                    f'=SUM(J2:J{last_r})',
                    100.0 if top10_total_val > 0 else 0.0
                ])

            style_excel_worksheet(
                ws_top,
                header_fill_hex="991B1B",
                currency_cols={10},
                pct_cols={11},
                int_cols={1, 8, 9},
                total_row_idx=total_row_idx
            )
            if top10_rows and top10_total_val > 0:
                add_excel_bar_chart(
                    ws_top, 'M2', 'ТОП-10 дефіцитних артикулів за упущеною вигодою (EUR)',
                    ws_top, cat_col=2, val_cols=[10], min_row=2, max_row=1 + len(top10_rows),
                    chart_type="bar", grouping="clustered", colors=["DC2626"], width=17.5, height=11.0
                )

        output.seek(0)
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f'Mayer_CRM_TOP10_Lost_Demand_{datetime.now().strftime("%Y-%m-%d_%H%M")}.xlsx'
        )

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        wb = writer.book
        ws = wb.create_sheet(title='Упущений попит')
        if 'Sheet' in wb.sheetnames:
            del wb['Sheet']

        headers = [
            'Дата', 'Артикул', 'Назва / Бренд', 'Клієнт', 'К-сть',
            'Каталог MAYER', 'Склад Україна', 'Ціна, EUR', 'Джерело ціни',
            'Виробник', 'Вартість упущеної вигоди, EUR', 'Коментар',
            'Група запчастин', 'Моделі техніки та тип деталі'
        ]
        ws.append(headers)

        for row_idx, item in enumerate(filtered, start=2):
            ws.append([
                item['created_at'],
                item['article'],
                item['title'],
                item['client_name'],
                item['quantity'],
                item['in_mayer_catalog'],
                item['warehouse_ukraine'],
                item['price'],
                item['price_source'],
                item['manufacturer_type'],
                f"=E{row_idx}*H{row_idx}",
                item['note'],
                item['part_group'],
                item['machine_model_part_type']
            ])

        total_row_idx = None
        if filtered:
            last_data_row = len(filtered) + 1
            total_row_idx = last_data_row + 1
            unique_groups_cnt = len({x['part_group'] for x in filtered if x['part_group']})
            ws.append([
                'РАЗОМ', '', f'Позицій: {len(filtered)}', '',
                f"=SUM(E2:E{last_data_row})",
                '', '', '', '', '',
                f"=SUM(K2:K{last_data_row})",
                '', f'Груп: {unique_groups_cnt}', ''
            ])

        style_excel_worksheet(
            ws,
            header_fill_hex="991B1B",
            currency_cols={8, 11},
            int_cols={5},
            total_row_idx=total_row_idx
        )

        # Аркуш 2: Зведена аналітика (Каталог + Групи запчастин)
        ws_sum = wb.create_sheet(title='Зведена аналітика')
        ws_sum.append(['Категорія', 'К-сть запитів', 'Усього шт.', 'Вартість упущеної вигоди, EUR', 'Частка, %'])
        total_val_all = sum(x['lost_value'] for x in filtered)
        summary_groups = [
            ('В каталозі MAYER: Так (Склад Україна: Так)', [x for x in filtered if x['in_mayer_catalog'] == 'Так' and x['warehouse_ukraine'] == 'Так']),
            ('В каталозі MAYER: Так (Склад Україна: Ні)', [x for x in filtered if x['in_mayer_catalog'] == 'Так' and x['warehouse_ukraine'] != 'Так']),
            ('Немає в каталозі MAYER: Ні', [x for x in filtered if x['in_mayer_catalog'] == 'Ні'])
        ]
        for label, grp in summary_groups:
            g_qty = sum(x['quantity'] for x in grp)
            g_val = round(sum(x['lost_value'] for x in grp), 2)
            g_pct = round((g_val / total_val_all * 100.0), 1) if total_val_all > 0 else 0.0
            ws_sum.append([label, len(grp), g_qty, g_val, g_pct])
        ws_sum.append(['РАЗОМ', len(filtered), sum(x['quantity'] for x in filtered), round(total_val_all, 2), 100.0 if total_val_all > 0 else 0.0])

        style_excel_worksheet(
            ws_sum,
            header_fill_hex="1E293B",
            currency_cols={4},
            pct_cols={5},
            int_cols={2, 3},
            total_row_idx=5
        )
        if total_val_all > 0:
            add_excel_pie_chart(
                ws_sum, 'G2', 'Структура упущеної вигоди (Каталог MAYER / Склад UA)',
                ws_sum, cat_col=1, val_col=4, min_row=2, max_row=4, doughnut=True, width=15.5, height=9.5
            )

        # Аркуш 3: Аналітика за групами запчастин
        ws_grp = wb.create_sheet(title='За групами запчастин')
        ws_grp.append([
            'Група запчастин', 'К-сть запитів', 'Усього шт.',
            'Вартість упущеної вигоди, EUR', 'Частка, %',
            'Немає в MAYER (запитів)', 'Немає в MAYER (EUR)'
        ])
        grp_buckets = {}
        for x in filtered:
            g_name = x['part_group'] or 'Не вказано'
            grp_buckets.setdefault(g_name, []).append(x)
        sorted_grps = sorted(
            grp_buckets.items(),
            key=lambda kv: (-sum(i['lost_value'] for i in kv[1]), -len(kv[1]), kv[0])
        )
        for g_name, g_items in sorted_grps:
            g_qty = sum(i['quantity'] for i in g_items)
            g_val = round(sum(i['lost_value'] for i in g_items), 2)
            g_pct = round((g_val / total_val_all * 100.0), 1) if total_val_all > 0 else 0.0
            not_mayer = [i for i in g_items if i['in_mayer_catalog'] != 'Так']
            nm_val = round(sum(i['lost_value'] for i in not_mayer), 2)
            ws_grp.append([g_name, len(g_items), g_qty, g_val, g_pct, len(not_mayer), nm_val])
        not_mayer_all = [x for x in filtered if x['in_mayer_catalog'] != 'Так']
        ws_grp.append([
            'РАЗОМ', len(filtered), sum(x['quantity'] for x in filtered),
            round(total_val_all, 2), 100.0 if total_val_all > 0 else 0.0,
            len(not_mayer_all), round(sum(x['lost_value'] for x in not_mayer_all), 2)
        ])
        style_excel_worksheet(
            ws_grp,
            header_fill_hex="0F172A",
            currency_cols={4, 7},
            pct_cols={5},
            int_cols={2, 3, 6},
            total_row_idx=len(sorted_grps) + 2
        )
        if sorted_grps and total_val_all > 0:
            add_excel_bar_chart(
                ws_grp, 'I2', 'Упущена вигода за групами запчастин (EUR)',
                ws_grp, cat_col=1, val_cols=[4, 7], min_row=2, max_row=1 + min(len(sorted_grps), 12),
                chart_type="bar", grouping="clustered", colors=["DC2626", "F59E0B"], width=18.0, height=11.0
            )

    output.seek(0)
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Mayer_CRM_Lost_Demand_{datetime.now().strftime("%Y-%m-%d_%H%M")}.xlsx'
    )

@app.route('/import_lost_demand_excel', methods=['POST'])
@login_required
def import_lost_demand_excel():
    file = request.files.get('excel_file')
    default_status = request.form.get('default_status', 'lost').strip() or 'lost'
    skip_duplicates = request.form.get('skip_duplicates') == 'on'
    update_existing = request.form.get('update_existing') == 'on'
    create_missing_clients = request.form.get('create_missing_clients') == 'on'

    if default_status not in ('lost', 'waiting', 'replaced'):
        default_status = 'lost'

    if not file or file.filename == '':
        return redirect(url_for('index', tab='demand'))

    def clean_val(val):
        if pd.isna(val):
            return ''
        s = str(val).strip()
        if s.lower() in ('nan', 'nat', 'none'):
            return ''
        if s.endswith('.0') and s[:-2].replace('-', '').isdigit():
            s = s[:-2]
        return s

    def normalize_client_name(name):
        s = (name or '').lower().strip()
        s = re.sub(r'[«»„“”"\'\.,\-_/\\()]+', ' ', s)
        return re.sub(r'\s+', ' ', s).strip()

    def parse_demand_date(val, fallback_str):
        s = clean_val(val)
        if not s:
            return fallback_str
        m_iso = re.match(r'^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2})(?::\d{2})?)?$', s)
        if m_iso:
            date_part, time_part = m_iso.group(1), m_iso.group(2)
            if time_part and time_part != '00:00':
                return f"{date_part} {time_part}"
            return date_part
        try:
            dt = pd.to_datetime(s, dayfirst=True)
            if pd.isna(dt):
                return fallback_str
            return dt.strftime('%Y-%m-%d %H:%M') if (dt.hour or dt.minute) else dt.strftime('%Y-%m-%d')
        except Exception:
            return s

    def parse_price_val(val):
        s = clean_val(val).replace('€', '').replace('EUR', '').replace('eur', '')
        return parse_float_safe(s, 0.0)

    def map_status(raw_st):
        st = (raw_st or '').strip().lower()
        if not st:
            return default_status
        if 'очік' in st or 'wait' in st:
            return 'waiting'
        if 'аналог' in st or 'замін' in st or 'replac' in st:
            return 'replaced'
        if 'відмов' in st or 'немає' in st or 'lost' in st:
            return 'lost'
        return default_status

    imported_count = 0
    updated_count = 0
    skipped_count = 0
    unmatched_clients = []

    try:
        df = pd.read_excel(file, dtype=str)
        col_map = {str(c).strip().lower(): c for c in df.columns}

        def get_col(row, aliases):
            for alias in aliases:
                real_col = col_map.get(alias.lower())
                if real_col is not None:
                    return clean_val(row.get(real_col, ''))
            return ''

        conn = get_db_connection()
        cursor = conn.cursor()

        # Завантажуємо всіх клієнтів для точного та нормалізованого співставлення
        cursor.execute("SELECT id, name FROM clients")
        db_clients = cursor.fetchall()
        exact_client_map = {}
        norm_client_map = {}
        for cid, cname in db_clients:
            if cname:
                exact_client_map[cname.strip().lower()] = int(cid)
                norm_client_map[normalize_client_name(cname)] = int(cid)

        # Завантажуємо існуючі записи для захисту від дублікатів та оновлення
        existing_by_full = {}
        existing_by_short = {}
        if skip_duplicates or update_existing:
            cursor.execute("""
                SELECT id, COALESCE(created_at, ''), LOWER(COALESCE(article, '')),
                       COALESCE(quantity, 1), COALESCE(client_id, -1), LOWER(COALESCE(title, ''))
                FROM lost_demand
            """)
            for r in cursor.fetchall():
                rec_id = int(r[0])
                full_k = (r[1], r[2], int(r[3]), int(r[4]), r[5])
                short_k = (r[1], r[2], int(r[3]), int(r[4]))
                existing_by_full[full_k] = rec_id
                existing_by_short.setdefault(short_k, rec_id)

        fallback_date = datetime.now().strftime("%Y-%m-%d")
        today_str = datetime.now().strftime("%Y-%m-%d")

        for _, row in df.iterrows():
            raw_date_col = get_col(row, ['Дата', 'created_at'])
            article = get_col(row, ['Артикул', 'Артикул / OEM', 'OEM', 'article'])
            if not article or article.upper() == 'РАЗОМ' or raw_date_col.upper() == 'РАЗОМ':
                continue

            created_at = parse_demand_date(raw_date_col, fallback_date)
            title = get_col(row, ['Назва / Бренд', 'Назва', 'Бренд', 'title'])

            raw_qty = get_col(row, ['К-сть', 'Кількість', 'quantity'])
            qty_val = max(1, int(round(parse_float_safe(raw_qty, 1.0))))

            raw_cat = get_col(row, ['Каталог MAYER', 'Наявність в каталозі MAYER', 'in_mayer_catalog'])
            in_mayer_catalog = normalize_yes_no(raw_cat)

            raw_wh = get_col(row, ['Склад Україна', 'Склад UA', 'warehouse_ukraine'])
            warehouse_ukraine = normalize_yes_no(raw_wh) if in_mayer_catalog == 'Так' else 'Ні'

            price_val = parse_price_val(get_col(row, ['Ціна, €', 'Ціна, EUR', 'Ціна', 'price']))
            lost_val_col = parse_price_val(get_col(row, ['Упущена вигода, €', 'Вартість упущеної вигоди, EUR']))
            if price_val == 0.0 and lost_val_col > 0 and qty_val > 0:
                price_val = round(lost_val_col / qty_val, 2)

            price_source = get_col(row, ['Джерело ціни', 'Джерело', 'price_source'])
            if price_source in ('-', '—'):
                price_source = ''

            manufacturer_type = normalize_manufacturer_type(
                get_col(row, ['Виробник', 'Тип виробника', 'Оригінал / Замінник', 'manufacturer_type'])
            )

            part_group = resolve_part_group(
                get_col(row, ['Група запчастин', 'Група', 'part_group'])
            )
            machine_model_part_type = get_col(
                row,
                ['Моделі техніки та тип деталі', 'Моделі техніки / тип деталі', 'Моделі техніки', 'Тип деталі', 'machine_model_part_type']
            )[:300]
            if machine_model_part_type in ('-', '—'):
                machine_model_part_type = ''

            status_val = map_status(get_col(row, ['Статус', 'status']))
            note_val = get_col(row, ['Коментар', 'Примітка', 'note'])

            client_name = get_col(row, ['Клієнт', 'Компанія', 'client'])
            if client_name in ('-', '—'):
                client_name = ''
            client_id = None
            if client_name:
                client_id = exact_client_map.get(client_name.lower())
                if client_id is None:
                    client_id = norm_client_map.get(normalize_client_name(client_name))

                if client_id is None:
                    if create_missing_clients:
                        cursor.execute(
                            """INSERT INTO clients (name, interest_level, deal_stage, mayer_reg, is_active, created_at)
                               VALUES (%s, 'не опрацьовано', 'none', 'Ні', TRUE, %s)
                               RETURNING id""",
                            (client_name, today_str)
                        )
                        client_id = int(cursor.fetchone()[0])
                        exact_client_map[client_name.lower()] = client_id
                        norm_client_map[normalize_client_name(client_name)] = client_id
                    else:
                        if client_name not in unmatched_clients:
                            unmatched_clients.append(client_name)
                        prefix = f"Клієнт з файлу: {client_name}"
                        note_val = f"{prefix} | {note_val}" if note_val else prefix

            dup_key = (created_at, article.lower(), qty_val, client_id if client_id is not None else -1, title.lower())
            short_key = (created_at, article.lower(), qty_val, client_id if client_id is not None else -1)
            matched_id = existing_by_full.get(dup_key) or existing_by_short.get(short_key)

            if matched_id is not None:
                if update_existing:
                    cursor.execute(
                        """UPDATE lost_demand
                           SET part_group = CASE WHEN %s != '' THEN %s ELSE part_group END,
                               machine_model_part_type = CASE WHEN %s != '' THEN %s ELSE machine_model_part_type END,
                               manufacturer_type = CASE WHEN %s != '' THEN %s ELSE manufacturer_type END,
                               price_source = CASE WHEN %s != '' THEN %s ELSE price_source END
                           WHERE id = %s""",
                        (part_group, part_group, machine_model_part_type, machine_model_part_type,
                         manufacturer_type, manufacturer_type, price_source, price_source, matched_id)
                    )
                    updated_count += 1
                    continue
                elif skip_duplicates:
                    skipped_count += 1
                    continue

            cursor.execute(
                """INSERT INTO lost_demand (client_id, article, title, quantity, status, note, created_at, in_mayer_catalog, price, price_source, warehouse_ukraine, manufacturer_type, part_group, machine_model_part_type)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (client_id, article, title, qty_val, status_val, note_val, created_at, in_mayer_catalog, price_val, price_source, warehouse_ukraine, manufacturer_type, part_group, machine_model_part_type)
            )
            new_id = int(cursor.fetchone()[0])
            existing_by_full[dup_key] = new_id
            existing_by_short.setdefault(short_key, new_id)
            imported_count += 1

        conn.commit()
        cursor.close()
        conn.close()
    except Exception as e:
        print(f"❌ Помилка імпорту упущеного попиту: {e}")
        return redirect(url_for('index', tab='demand', ld_error=str(e)))

    return redirect(url_for(
        'index',
        tab='demand',
        ld_imported=imported_count,
        ld_updated=updated_count,
        ld_skipped=skipped_count,
        ld_unmatched=', '.join(unmatched_clients)
    ))

@app.route('/send_client_email', methods=['POST'])
@login_required
def send_client_email():
    client_id = request.form.get('client_id')
    to_email = request.form.get('email', '').strip()
    subject = request.form.get('subject', '').strip()
    body_text = request.form.get('body', '').strip()
    body_html = request.form.get('body_html', '').strip()
    promo_banner = request.form.get('promo_banner', '').strip()
    price_files = request.form.getlist('price_files')
    custom_files = [f for f in request.files.getlist('custom_attachments') if f and f.filename]
    
    if to_email and (body_html or body_text):
        attached_names = list(price_files) + [os.path.basename(f.filename) for f in custom_files]
        success = send_email_notification(
            to_email,
            subject,
            body_text,
            promo_banner=promo_banner,
            server_attachments=price_files,
            uploaded_files=custom_files,
            body_html=body_html
        )
        if success:
            current_date = datetime.now().strftime("%Y-%m-%d %H:%M")
            conn = get_db_connection()
            cursor = conn.cursor()
            
            extras = []
            if promo_banner:
                extras.append(f"Банер: {promo_banner}")
            if attached_names:
                extras.append(f"Файли: {', '.join(attached_names)}")
            extras_log = f" (+ {'; '.join(extras)})" if extras else ""
            log_text = f"Надіслано фірмовий HTML-Email{extras_log}. Тема: \"{subject}\""
            
            cursor.execute(
                "INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)",
                (client_id, current_date, log_text, 'Продажі')
            )
            conn.commit()
            cursor.close()
            conn.close()
    return redirect(url_for('client_detail', client_id=client_id))


@app.route('/save_email_template', methods=['POST'])
@login_required
def save_email_template():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    subject = (data.get('subject') or '').strip()
    body_html = (data.get('body_html') or '').strip()

    if not name or not body_html:
        return jsonify({'success': False, 'message': 'Вкажіть назву шаблону та текст листа!'})

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        cursor.execute(
            '''
            INSERT INTO email_templates (name, subject, body_html, created_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (name) DO UPDATE
            SET subject = EXCLUDED.subject, body_html = EXCLUDED.body_html, created_at = EXCLUDED.created_at
            RETURNING id
            ''',
            (name, subject, body_html, now_str)
        )
        tpl_id = cursor.fetchone()[0]
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({
            'success': True,
            'template': {'id': tpl_id, 'name': name, 'subject': subject, 'body_html': body_html},
            'message': f'Шаблон «{name}» успішно збережено!'
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'Помилка збереження: {str(e)}'})

@app.route('/delete_email_template/<int:template_id>', methods=['POST'])
@login_required
def delete_email_template(template_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM email_templates WHERE id = %s", (template_id,))
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'message': 'Шаблон видалено.'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Помилка видалення: {str(e)}'})

@app.route('/sync_emails', methods=['POST'])
@login_required
def sync_emails():
    if not MAIL_USERNAME or not MAIL_PASSWORD:
        return jsonify({'success': False, 'message': 'Налаштування IMAP відсутні на Render!'})
    try:
        mail = imaplib.IMAP4_SSL('mail.adm.tools', 993)
        mail.login(MAIL_USERNAME, MAIL_PASSWORD)
        mail.select("INBOX")
        
        status, response_data = mail.search(None, 'UNSEEN')
        email_ids = response_data[0].split()
        
        if not email_ids:
            mail.close()
            mail.logout()
            return jsonify({'success': True, 'message': 'Вхідна скринька перевірена. Нових листів від дилерів немає.'})

        conn = get_db_connection()
        cursor = conn.cursor()
        imported_count = 0

        for e_id in email_ids:
            _, msg_data = mail.fetch(e_id, '(RFC822)')
            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)
            
            from_header = msg.get("From", "")
            from_email = email.utils.parseaddr(from_header)[1].lower().strip()
            
            subject_header = msg.get("Subject", "")
            subject_decoded = ""
            for part, encoding in decode_header(subject_header):
                if isinstance(part, bytes):
                    subject_decoded += part.decode(encoding or 'utf-8', errors='ignore')
                else:
                    subject_decoded += str(part)
            
            cursor.execute(
                "SELECT id FROM clients WHERE LOWER(email) = %s OR LOWER(email_2) = %s",
                (from_email, from_email)
            )
            client_row = cursor.fetchone()
            
            if client_row:
                client_id = client_row[0]
                email_body = decode_email_body(msg)
                
                final_history_text = f"[📩 Вхідний лист] Тема: \"{subject_decoded.strip()}\"\n\n{email_body}"
                current_date = datetime.now().strftime("%Y-%m-%d %H:%M")
                
                cursor.execute(
                    "INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)",
                    (client_id, current_date, final_history_text, 'Продажі')
                )
                mail.store(e_id, '+FLAGS', '\\Seen')
                imported_count += 1
        
        conn.commit()
        cursor.close()
        conn.close()
        mail.close()
        mail.logout()
        
        return jsonify({'success': True, 'message': f'Синхронізація завершена! Успішно імпортовано відповідей: {imported_count}'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Помилка IMAP: {str(e)}'})

@app.route('/add_task', methods=['POST'])
@login_required
def add_task():
    text = request.form.get('text')
    deadline = request.form.get('deadline', '')
    author = request.form.get('author', 'Продажі')
    if text and deadline:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO tasks (text, deadline, author, status) VALUES (%s, %s, %s, 'in_progress')", (text, deadline, author))
        conn.commit()
        cursor.close()
        conn.close()
    return redirect(url_for('index', tab='tasks'))

@app.route('/edit_task/<int:task_id>', methods=['POST'])
@login_required
def edit_task(task_id):
    text = request.form.get('text', '').strip()
    deadline = request.form.get('deadline', '').strip()
    author = request.form.get('author', 'Продажі')
    if text and deadline:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE tasks SET text=%s, deadline=%s, author=%s WHERE id=%s", (text, deadline, author, task_id))
        conn.commit()
        cursor.close()
        conn.close()
    return redirect(url_for('index', tab='tasks'))

@app.route('/toggle_task/<int:task_id>', methods=['POST'])
@login_required
def toggle_task(task_id):
    current_status = request.form.get('current_status')
    new_status = 'completed' if current_status == 'in_progress' else 'in_progress'
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE tasks SET status=%s WHERE id=%s", (new_status, task_id))
    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('index', tab='tasks'))

@app.route('/delete_task/<int:task_id>', methods=['POST'])
@login_required
def delete_task(task_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM tasks WHERE id=%s", (task_id,))
    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('index', tab='tasks'))

@app.route('/add_client', methods=['POST'])
@login_required
def add_client():
    name = request.form.get('name')
    country = request.form.get('country', '')
    address = request.form.get('address', '')
    buyer_type = request.form.get('buyer_type', '')
    acquisition_channel = request.form.get('acquisition_channel', '').strip()
    created_at = request.form.get('created_at', '').strip()
    if not created_at:
        created_at = datetime.now().strftime("%Y-%m-%d")

    interest_level = request.form.get('interest_level', 'не опрацьовано')
    deal_stage = request.form.get('deal_stage', 'none')
    website = request.form.get('website', '')
    next_event_date = request.form.get('next_event_date', '')
    next_event_type = request.form.get('next_event_type', '')
    mayer_reg = request.form.get('mayer_reg', 'Ні')
    whatsapp_1 = request.form.get('whatsapp_1', '')
    whatsapp_2 = request.form.get('whatsapp_2', '')
    aftermarket_companies = request.form.get('aftermarket_companies', '').strip()
    eima_meeting = request.form.get('eima_meeting', '')
    promo_offer_brand = request.form.get('promo_offer_brand', '').strip()
    promo_offer_part = request.form.get('promo_offer_part', '').strip()
    manual_abc = request.form.get('manual_abc', '').strip().upper()
    if manual_abc not in ('A', 'B', 'C'):
        manual_abc = ''
    
    if interest_level != 'зацікавленість':
        deal_stage = 'none'

    selected_brands = request.form.getlist('brands')
    brands = ", ".join(selected_brands) if selected_brands else ""
    
    contact_person = request.form.get('contact_person', '')
    position = request.form.get('position', '')
    phone = request.form.get('phone', '')
    email = request.form.get('email', '')
    
    contact_person_2 = request.form.get('contact_person_2', '')
    position_2 = request.form.get('position_2', '')
    phone_2 = request.form.get('phone_2', '')
    email_2 = request.form.get('email_2', '')
    
    if name:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO clients (name, country, address, contact_person, position, phone, email, website, buyer_type, acquisition_channel, created_at, brands, 
                                   contact_person_2, position_2, phone_2, email_2, interest_level, next_event_date, next_event_type, mayer_reg, whatsapp_1, whatsapp_2, deal_stage, aftermarket_companies, eima_meeting, promo_offer_brand, promo_offer_part, manual_abc) 
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (name, country, address, contact_person, position, phone, email, website, buyer_type, acquisition_channel, created_at, brands,
             contact_person_2, position_2, phone_2, email_2, interest_level, next_event_date, next_event_type, mayer_reg, whatsapp_1, whatsapp_2, deal_stage, aftermarket_companies, eima_meeting, promo_offer_brand, promo_offer_part, manual_abc)
        )
        conn.commit()
        cursor.close()
        conn.close()
    return redirect(url_for('index'))

@app.route('/edit_client/<int:client_id>', methods=['POST'])
@login_required
def edit_client(client_id):
    name = request.form.get('name')
    country = request.form.get('country', '')
    address = request.form.get('address', '')
    buyer_type = request.form.get('buyer_type', '')
    acquisition_channel = request.form.get('acquisition_channel', '').strip()
    created_at = request.form.get('created_at', '').strip()
    interest_level = request.form.get('interest_level', 'не опрацьовано')
    deal_stage = request.form.get('deal_stage', 'none')
    website = request.form.get('website', '')
    next_event_date = request.form.get('next_event_date', '')
    next_event_type = request.form.get('next_event_type', '')
    mayer_reg = request.form.get('mayer_reg', 'Ні')
    whatsapp_1 = request.form.get('whatsapp_1', '')
    whatsapp_2 = request.form.get('whatsapp_2', '')
    aftermarket_companies = request.form.get('aftermarket_companies', '').strip()
    eima_meeting = request.form.get('eima_meeting', '')
    promo_offer_brand = request.form.get('promo_offer_brand', '').strip()
    promo_offer_part = request.form.get('promo_offer_part', '').strip()
    manual_abc = request.form.get('manual_abc', '').strip().upper()
    if manual_abc not in ('A', 'B', 'C'):
        manual_abc = ''
    raw_manual_deals = request.form.get('manual_deals_count', '').strip()
    if raw_manual_deals == '':
        manual_deals_count = None
    else:
        try:
            manual_deals_count = max(0, int(raw_manual_deals))
        except Exception:
            manual_deals_count = None
    
    if interest_level != 'зацікавленість':
        deal_stage = 'none'
        
    selected_brands = request.form.getlist('brands')
    brands = ", ".join(selected_brands) if selected_brands else ""
    
    contact_person = request.form.get('contact_person', '')
    position = request.form.get('position', '')
    phone = request.form.get('phone', '')
    email = request.form.get('email', '')
    
    contact_person_2 = request.form.get('contact_person_2', '')
    position_2 = request.form.get('position_2', '')
    phone_2 = request.form.get('phone_2', '')
    email_2 = request.form.get('email_2', '')
    
    if name:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """UPDATE clients SET name=%s, country=%s, address=%s, contact_person=%s, position=%s, phone=%s, email=%s, 
                                  website=%s, buyer_type=%s, acquisition_channel=%s, created_at=%s, brands=%s, contact_person_2=%s, position_2=%s, 
                                  phone_2=%s, email_2=%s, interest_level=%s, next_event_date=%s, next_event_type=%s, mayer_reg=%s, whatsapp_1=%s, whatsapp_2=%s, deal_stage=%s, aftermarket_companies=%s, eima_meeting=%s, promo_offer_brand=%s, promo_offer_part=%s, manual_abc=%s, manual_deals_count=%s WHERE id=%s""",
            (name, country, address, contact_person, position, phone, email, website, buyer_type, acquisition_channel, created_at, brands,
             contact_person_2, position_2, phone_2, email_2, interest_level, next_event_date, next_event_type, mayer_reg, whatsapp_1, whatsapp_2, deal_stage, aftermarket_companies, eima_meeting, promo_offer_brand, promo_offer_part, manual_abc, manual_deals_count, client_id)
        )
        conn.commit()
        cursor.close()
        conn.close()
    return redirect(url_for('client_detail', client_id=client_id))

@app.route('/delete_client/<int:client_id>', methods=['POST'])
@login_required
def delete_client(client_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM clients WHERE id = %s", (client_id,))
    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('index'))

@app.route('/add_finance_plan', methods=['POST'])
@login_required
def add_finance_plan():
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    client_id = (request.form.get('client_id') or '').strip()
    planned_amount = request.form.get('planned_amount', 0)
    month_name = (request.form.get('month_name') or '').strip()
    if month_name == '-':
        month_name = ''
    actual_amount = request.form.get('actual_amount', 0)
    payment_date = (request.form.get('payment_date') or '').strip()
    if payment_date == '-':
        payment_date = ''
    raw_year = (request.form.get('plan_year') or str(datetime.now().year)).strip()
    ret_year = (request.form.get('current_finance_year') or raw_year).strip()
    ret_month = (request.form.get('current_finance_month') or '').strip()

    try:
        plan_year = int(raw_year)
    except Exception:
        plan_year = datetime.now().year

    p_amt = round(parse_float_safe(planned_amount, 0.0), 2)
    a_amt = round(parse_float_safe(actual_amount, 0.0), 2)

    if not client_id or not client_id.isdigit():
        if is_ajax:
            return jsonify({'success': False, 'message': 'Оберіть клієнта зі списку!'}), 400
        return redirect(url_for('index', tab='finance', finance_year=ret_year, finance_month=ret_month))

    cid_int = int(client_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT id, planned_amount, actual_amount, payment_date FROM sales_plans WHERE client_id = %s AND COALESCE(plan_year, 2026) = %s AND month_name = %s ORDER BY id DESC LIMIT 1",
        (cid_int, plan_year, month_name)
    )
    existing = cursor.fetchone()
    updated_existing = False

    if existing:
        plan_id = int(existing[0])
        cur_fact = float(existing[2] or 0)
        new_fact = round(cur_fact + a_amt, 2) if a_amt > 0 else round(cur_fact, 2)
        final_pay_date = payment_date if payment_date else (existing[3] or '')
        if final_pay_date == '-':
            final_pay_date = ''
        cursor.execute(
            "UPDATE sales_plans SET planned_amount = %s, actual_amount = %s, payment_date = %s, plan_year = %s WHERE id = %s",
            (p_amt, new_fact, final_pay_date if final_pay_date else None, plan_year, plan_id)
        )
        updated_existing = True
    else:
        new_fact = a_amt
        final_pay_date = payment_date
        cursor.execute(
            "INSERT INTO sales_plans (client_id, planned_amount, month_name, actual_amount, payment_date, plan_year) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (cid_int, p_amt, month_name, new_fact, final_pay_date if final_pay_date else None, plan_year)
        )
        plan_id = int(cursor.fetchone()[0])

    cursor.execute("SELECT name, country FROM clients WHERE id = %s", (cid_int,))
    cli_row = cursor.fetchone()
    cli_name = cli_row[0] if cli_row and cli_row[0] else ''
    cli_country = cli_row[1] if cli_row and cli_row[1] else '-'

    conn.commit()
    cursor.close()
    conn.close()

    if is_ajax:
        return jsonify({
            'success': True,
            'updated_existing': updated_existing,
            'plan': {
                'id': plan_id,
                'client_id': cid_int,
                'client_name': cli_name,
                'country': cli_country,
                'plan_year': plan_year,
                'planned_amount': p_amt,
                'month_name': month_name,
                'actual_amount': new_fact,
                'payment_date': final_pay_date or ''
            }
        })
    return redirect(url_for('index', tab='finance', finance_year=ret_year, finance_month=ret_month))

@app.route('/edit_finance_plan/<int:plan_id>', methods=['POST'])
@login_required
def edit_finance_plan(plan_id):
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    planned_amount = parse_float_safe(request.form.get('planned_amount', 0), 0.0)
    month_name = (request.form.get('month_name') or '').strip()
    if month_name == '-':
        month_name = ''
    actual_amount = parse_float_safe(request.form.get('actual_amount', 0), 0.0)
    payment_date = (request.form.get('payment_date') or '').strip()
    if payment_date == '-':
        payment_date = ''
    raw_year = (request.form.get('plan_year') or '2026').strip()
    ret_year = (request.form.get('current_finance_year') or raw_year).strip()
    ret_month = (request.form.get('current_finance_month') or '').strip()
    try:
        plan_year = int(raw_year)
    except Exception:
        plan_year = 2026

    p_amt = round(planned_amount, 2)
    a_amt = round(actual_amount, 2)

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE sales_plans SET planned_amount=%s, month_name=%s, actual_amount=%s, payment_date=%s, plan_year=%s WHERE id=%s RETURNING client_id",
        (p_amt, month_name, a_amt, payment_date if payment_date else None, plan_year, plan_id)
    )
    row = cursor.fetchone()
    cid = int(row[0]) if row else None
    conn.commit()
    cursor.close()
    conn.close()

    if is_ajax:
        return jsonify({
            'success': True,
            'plan': {
                'id': int(plan_id),
                'client_id': cid,
                'plan_year': plan_year,
                'planned_amount': p_amt,
                'month_name': month_name,
                'actual_amount': a_amt,
                'payment_date': payment_date
            }
        })
    return redirect(url_for('index', tab='finance', finance_year=ret_year, finance_month=ret_month))

@app.route('/delete_finance_plan/<int:plan_id>', methods=['POST'])
@login_required
def delete_finance_plan(plan_id):
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    ret_year = (request.form.get('current_finance_year') or request.form.get('finance_year') or str(datetime.now().year)).strip()
    ret_month = (request.form.get('current_finance_month') or '').strip()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM sales_plans WHERE id=%s", (plan_id,))
    conn.commit()
    cursor.close()
    conn.close()

    if is_ajax:
        return jsonify({'success': True, 'id': int(plan_id)})
    return redirect(url_for('index', tab='finance', finance_year=ret_year, finance_month=ret_month))

@app.route('/copy_finance_plan_year', methods=['POST'])
@login_required
def copy_finance_plan_year():
    try:
        source_year = int(request.form.get('source_year', '2026'))
        target_year = int(request.form.get('target_year', '2027'))
        growth_pct = float(request.form.get('growth_pct', '0') or 0)
    except Exception:
        return redirect(url_for('index', tab='finance', finance_year='2027'))

    base_field = request.form.get('base_field', 'planned').strip()
    if source_year == target_year:
        return redirect(url_for('index', tab='finance', finance_year=target_year))

    coeff = 1.0 + (growth_pct / 100.0)
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=DictCursor)
    cursor.execute(
        "SELECT client_id, month_name, planned_amount, actual_amount FROM sales_plans WHERE COALESCE(plan_year, 2026) = %s",
        (source_year,)
    )
    src_rows = cursor.fetchall()

    cursor.execute(
        "SELECT client_id, COALESCE(month_name, '') FROM sales_plans WHERE COALESCE(plan_year, 2026) = %s",
        (target_year,)
    )
    existing_target = {(int(r[0]), r[1]) for r in cursor.fetchall()}

    copied = 0
    for r in src_rows:
        cid = int(r['client_id'])
        m_name = r['month_name'] or ''
        if (cid, m_name) in existing_target:
            continue
        base_val = float(r['actual_amount'] or 0) if base_field == 'actual' else float(r['planned_amount'] or 0)
        if base_val <= 0 and base_field == 'actual':
            base_val = float(r['planned_amount'] or 0)
        new_planned = round(max(0.0, base_val * coeff), 2)
        cursor.execute(
            "INSERT INTO sales_plans (client_id, planned_amount, month_name, actual_amount, payment_date, plan_year) VALUES (%s, %s, %s, 0, NULL, %s)",
            (cid, new_planned, m_name, target_year)
        )
        existing_target.add((cid, m_name))
        copied += 1

    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('index', tab='finance', finance_year=target_year, plan_copied=copied))


@app.route('/upload_client_invoice/<int:client_id>', methods=['POST'])
@login_required
def upload_client_invoice(client_id):
    files = [f for f in request.files.getlist('invoice_files') if f and f.filename]
    add_to_finance = request.form.get('add_to_finance') == 'on'
    overwrite_existing = request.form.get('overwrite_existing') == 'on'
    note = request.form.get('note', '').strip()

    if not files:
        return redirect(url_for('client_detail', client_id=client_id))

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=DictCursor)

    cursor.execute("SELECT article, part_group FROM lost_demand WHERE part_group IS NOT NULL AND part_group != ''")
    oem_group_map = {}
    for r in cursor.fetchall():
        oem_k = normalize_oem_article(r['article'])
        if oem_k and oem_k not in oem_group_map:
            oem_group_map[oem_k] = r['part_group']

    uploaded_cnt = 0
    touched_years = set()
    for f in files:
        try:
            pdf_bytes = f.read()
            if not pdf_bytes:
                continue
            fname = os.path.basename(f.filename)
            parsed = parse_mayer_invoice_pdf_bytes(pdf_bytes, filename=fname)

            inv_no = parsed.get('invoice_number') or os.path.splitext(fname)[0]
            inv_date = parsed.get('invoice_date') or datetime.now().strftime("%Y-%m-%d")
            buyer_name = parsed.get('buyer_name') or ''
            total_amt = float(parsed.get('total_amount') or 0)
            goods_amt = float(parsed.get('goods_amount') or 0)
            ship_amt = float(parsed.get('shipping_amount') or 0)
            vat_pct = float(parsed.get('vat_pct') or 0)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

            inv_yr, _ = extract_year_month_from_date(inv_date)

            cursor.execute(
                "SELECT id, invoice_date FROM client_invoices WHERE client_id = %s AND LOWER(invoice_number) = LOWER(%s)",
                (client_id, inv_no)
            )
            ex = cursor.fetchone()
            if ex:
                if overwrite_existing:
                    old_yr, _ = extract_year_month_from_date(ex['invoice_date'])
                    touched_years.add(old_yr)
                    inv_id = int(ex['id'])
                    cursor.execute("DELETE FROM client_invoice_items WHERE invoice_id = %s", (inv_id,))
                    cursor.execute("""
                        UPDATE client_invoices
                        SET invoice_date=%s, buyer_name=%s, total_amount=%s, goods_amount=%s,
                            shipping_amount=%s, vat_pct=%s, file_name=%s, note=%s
                        WHERE id=%s
                    """, (inv_date, buyer_name, total_amt, goods_amt, ship_amt, vat_pct, fname, note, inv_id))
                else:
                    continue
            else:
                cursor.execute("""
                    INSERT INTO client_invoices (
                        client_id, invoice_number, invoice_date, buyer_name,
                        total_amount, goods_amount, shipping_amount, vat_pct,
                        currency, file_name, note, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'EUR', %s, %s, %s)
                    RETURNING id
                """, (client_id, inv_no, inv_date, buyer_name, total_amt, goods_amt, ship_amt, vat_pct, fname, note, now_str))
                inv_id = int(cursor.fetchone()[0])

            for item in parsed.get('items') or []:
                oem_code = item.get('oem_article') or normalize_oem_article(item.get('article'))
                p_grp = oem_group_map.get(oem_code, '') if not item.get('is_service') else ''
                cursor.execute("""
                    INSERT INTO client_invoice_items (
                        invoice_id, client_id, item_no, article, oem_article, hs_code,
                        description, quantity, unit_price, amount, is_service, part_group
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    inv_id, client_id, int(item.get('item_no') or 1),
                    item.get('article') or '', oem_code, item.get('hs_code') or '',
                    item.get('description') or '', float(item.get('quantity') or 1),
                    float(item.get('unit_price') or 0), float(item.get('amount') or 0),
                    bool(item.get('is_service')), p_grp
                ))

            touched_years.add(inv_yr)
            uploaded_cnt += 1
        except Exception as e:
            print(f"❌ Помилка завантаження інвойсу {getattr(f, 'filename', '')}: {e}")

    if add_to_finance and touched_years:
        sync_client_invoices_to_sales_plans(cursor, client_id, years_to_sync=touched_years)

    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('client_detail', client_id=client_id, inv_uploaded=uploaded_cnt))


@app.route('/add_client_invoice_manual/<int:client_id>', methods=['POST'])
@login_required
def add_client_invoice_manual(client_id):
    inv_no = request.form.get('invoice_number', '').strip()
    inv_date = request.form.get('invoice_date', '').strip() or datetime.now().strftime("%Y-%m-%d")
    article = request.form.get('article', '').strip()
    description = request.form.get('description', '').strip()
    qty = parse_float_eu(request.form.get('quantity', 1), 1.0)
    unit_price = parse_float_eu(request.form.get('unit_price', 0), 0.0)
    amount = round(qty * unit_price, 2)
    is_service = request.form.get('is_service') == 'on'
    part_group = resolve_part_group(request.form.get('part_group', ''))
    note = request.form.get('note', '').strip()

    if inv_no:
        conn = get_db_connection()
        cursor = conn.cursor()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        g_amt = 0.0 if is_service else amount
        s_amt = amount if is_service else 0.0
        cursor.execute("""
            INSERT INTO client_invoices (
                client_id, invoice_number, invoice_date, total_amount,
                goods_amount, shipping_amount, vat_pct, currency, note, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, 0, 'EUR', %s, %s)
            RETURNING id
        """, (client_id, inv_no, inv_date, amount, g_amt, s_amt, note, now_str))
        inv_id = int(cursor.fetchone()[0])
        if article or description or amount > 0:
            cursor.execute("""
                INSERT INTO client_invoice_items (
                    invoice_id, client_id, item_no, article, oem_article,
                    description, quantity, unit_price, amount, is_service, part_group
                ) VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (inv_id, client_id, article, normalize_oem_article(article), description, qty, unit_price, amount, is_service, part_group))
        inv_yr, _ = extract_year_month_from_date(inv_date)
        sync_client_invoices_to_sales_plans(cursor, client_id, years_to_sync={inv_yr})
        conn.commit()
        cursor.close()
        conn.close()
    return redirect(url_for('client_detail', client_id=client_id))


@app.route('/add_invoice_item/<int:invoice_id>', methods=['POST'])
@login_required
def add_invoice_item(invoice_id):
    client_id = request.form.get('client_id')
    article = request.form.get('article', '').strip()
    description = request.form.get('description', '').strip()
    qty = parse_float_eu(request.form.get('quantity', 1), 1.0)
    unit_price = parse_float_eu(request.form.get('unit_price', 0), 0.0)
    amount = round(qty * unit_price, 2)
    is_service = request.form.get('is_service') == 'on'
    part_group = resolve_part_group(request.form.get('part_group', ''))

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COALESCE(MAX(item_no), 0) + 1, client_id FROM client_invoice_items WHERE invoice_id = %s GROUP BY client_id", (invoice_id,))
    row = cursor.fetchone()
    next_no = int(row[0]) if row else 1
    cid = int(client_id) if (client_id and str(client_id).isdigit()) else (int(row[1]) if row else None)
    if cid is None:
        cursor.execute("SELECT client_id FROM client_invoices WHERE id = %s", (invoice_id,))
        r2 = cursor.fetchone()
        cid = int(r2[0]) if r2 else 0

    cursor.execute("""
        INSERT INTO client_invoice_items (
            invoice_id, client_id, item_no, article, oem_article,
            description, quantity, unit_price, amount, is_service, part_group
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (invoice_id, cid, next_no, article, normalize_oem_article(article), description, qty, unit_price, amount, is_service, part_group))
    recalculate_invoice_totals(cursor, invoice_id)
    cursor.execute("SELECT invoice_date FROM client_invoices WHERE id = %s", (invoice_id,))
    dt_row = cursor.fetchone()
    if dt_row and cid:
        inv_yr, _ = extract_year_month_from_date(dt_row[0])
        sync_client_invoices_to_sales_plans(cursor, cid, years_to_sync={inv_yr})
    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for('client_detail', client_id=cid))


@app.route('/delete_invoice_item/<int:item_id>', methods=['POST'])
@login_required
def delete_invoice_item(item_id):
    client_id = request.form.get('client_id')
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT invoice_id, client_id FROM client_invoice_items WHERE id = %s", (item_id,))
    row = cursor.fetchone()
    if row:
        inv_id, cid = int(row[0]), int(row[1])
        cursor.execute("SELECT invoice_date FROM client_invoices WHERE id = %s", (inv_id,))
        dt_row = cursor.fetchone()
        cursor.execute("DELETE FROM client_invoice_items WHERE id = %s", (item_id,))
        recalculate_invoice_totals(cursor, inv_id)
        if dt_row:
            inv_yr, _ = extract_year_month_from_date(dt_row[0])
            sync_client_invoices_to_sales_plans(cursor, cid, years_to_sync={inv_yr})
        conn.commit()
        client_id = cid
    cursor.close()
    conn.close()
    return redirect(url_for('client_detail', client_id=client_id))


@app.route('/delete_client_invoice/<int:invoice_id>', methods=['POST'])
@login_required
def delete_client_invoice(invoice_id):
    client_id = request.form.get('client_id')
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT client_id, invoice_date FROM client_invoices WHERE id = %s", (invoice_id,))
    inv_row = cursor.fetchone()
    cursor.execute("DELETE FROM client_invoices WHERE id = %s", (invoice_id,))
    if inv_row:
        cid = int(inv_row[0])
        inv_yr, _ = extract_year_month_from_date(inv_row[1])
        sync_client_invoices_to_sales_plans(cursor, cid, years_to_sync={inv_yr})
        client_id = cid
    conn.commit()
    cursor.close()
    conn.close()
    if client_id:
        return redirect(url_for('client_detail', client_id=client_id))
    return redirect(url_for('index', tab='demand'))


@app.route('/export_lost_demand_report_excel')
@login_required
def export_lost_demand_report_excel():
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    in_catalog = request.args.get('in_catalog', '').strip()
    warehouse_ua = request.args.get('warehouse_ukraine', '').strip()
    manufacturer = request.args.get('manufacturer_type', '').strip()
    brand_f = request.args.get('brand', '').strip().lower()
    part_group_f = request.args.get('part_group', '').strip()
    country_f = request.args.get('country', '').strip().lower()
    client_id_f = request.args.get('client_id', '').strip()

    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=DictCursor)
    cur.execute("""
        SELECT ld.*, c.name AS client_name, COALESCE(NULLIF(c.country, ''), 'Не вказано') AS client_country
        FROM lost_demand ld
        LEFT JOIN clients c ON ld.client_id = c.id
        ORDER BY ld.created_at DESC, ld.id DESC
    """)
    raw_ld = cur.fetchall()

    cur.execute("""
        SELECT ci.*, c.name AS client_name, COALESCE(NULLIF(c.country, ''), 'Не вказано') AS client_country
        FROM client_invoices ci
        JOIN clients c ON ci.client_id = c.id
        ORDER BY ci.invoice_date DESC, ci.id DESC
    """)
    raw_inv = cur.fetchall()
    cur.close()
    conn.close()

    def norm_brand_name(t):
        s = (t or '').strip()
        low = s.lower()
        for b in ['Vaderstad', 'Horsch', 'Pottinger', 'Gaspardo', 'Kverneland', 'Bednar']:
            if b.lower() in low or (b == 'Vaderstad' and 'väderstad' in low) or (b == 'Pottinger' and 'pöttinger' in low):
                return b
        return s if s else 'Не вказано'

    ld_items = []
    for r in raw_ld:
        dt = str(r.get('created_at') or '')[:10]
        in_cat = normalize_yes_no(r.get('in_mayer_catalog'))
        wh = normalize_yes_no(r.get('warehouse_ukraine')) if in_cat == 'Так' else 'Ні'
        mfr = normalize_manufacturer_type(r.get('manufacturer_type'))
        pg = str(r.get('part_group') or '').strip()
        br = norm_brand_name(r.get('title'))
        cntry = str(r.get('client_country') or 'Не вказано')
        cid = int(r['client_id']) if r.get('client_id') else None

        if date_from and dt < date_from:
            continue
        if date_to and dt > date_to:
            continue
        if in_catalog and in_cat != in_catalog:
            continue
        if warehouse_ua and (in_cat != 'Так' or wh != warehouse_ua):
            continue
        if manufacturer:
            if manufacturer == '__none__' and mfr != '':
                continue
            elif manufacturer != '__none__' and mfr != manufacturer:
                continue
        if brand_f and br.lower() != brand_f:
            continue
        if part_group_f:
            if part_group_f == '__none__' and pg != '':
                continue
            elif part_group_f != '__none__' and pg != part_group_f:
                continue
        if country_f and cntry.lower() != country_f:
            continue
        if client_id_f and str(cid or '') != client_id_f:
            continue

        qty = int(r.get('quantity') or 0)
        price = round(float(r.get('price') or 0), 2)
        ld_items.append({
            'date': dt, 'month': dt[:7] if len(dt) >= 7 else 'Невідомо',
            'article': r.get('article') or '', 'brand': br, 'title': r.get('title') or '',
            'quantity': qty, 'in_mayer_catalog': in_cat, 'warehouse_ukraine': wh,
            'price': price, 'lost_value': round(qty * price, 2),
            'price_source': str(r.get('price_source') or '').strip(),
            'manufacturer_type': mfr, 'part_group': pg or 'Не вказано',
            'machine_model_part_type': str(r.get('machine_model_part_type') or '').strip(),
            'client_id': cid, 'client_name': r.get('client_name') or 'Без клієнта', 'country': cntry
        })

    inv_items = []
    for r in raw_inv:
        dt = str(r.get('invoice_date') or '')[:10]
        cntry = str(r.get('client_country') or 'Не вказано')
        cid = int(r['client_id'])
        if date_from and dt < date_from:
            continue
        if date_to and dt > date_to:
            continue
        if country_f and cntry.lower() != country_f:
            continue
        if client_id_f and str(cid) != client_id_f:
            continue
        inv_items.append({
            'date': dt, 'month': dt[:7] if len(dt) >= 7 else 'Невідомо',
            'invoice_number': r.get('invoice_number') or '',
            'client_id': cid, 'client_name': r.get('client_name') or '',
            'country': cntry,
            'goods_amount': round(float(r.get('goods_amount') or 0), 2),
            'shipping_amount': round(float(r.get('shipping_amount') or 0), 2),
            'total_amount': round(float(r.get('total_amount') or 0), 2),
            'note': r.get('note') or ''
        })

    total_lost = round(sum(x['lost_value'] for x in ld_items), 2)
    total_sales = round(sum(x['goods_amount'] for x in inv_items), 2)
    total_shipping_ignored = round(sum(x['shipping_amount'] for x in inv_items), 2)
    total_demand = round(total_lost + total_sales, 2)
    lost_share = round(total_lost / total_demand * 100.0, 1) if total_demand > 0 else 0.0

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        wb = writer.book
        if 'Sheet' in wb.sheetnames:
            del wb['Sheet']

        ws0 = wb.create_sheet(title='Дашборд і Зведення')
        ws0.append(['Показник', 'Значення', 'Примітка'])
        period_lbl = f"{date_from or 'початок'} — {date_to or 'сьогодні'}"
        ws0.append(['Період звіту', period_lbl, f"Країна: {country_f or 'усі'} | Група: {part_group_f or 'усі'}"])
        ws0.append(['Упущена вигода, EUR', total_lost, f"Записів: {len(ld_items)} · {sum(x['quantity'] for x in ld_items)} шт."])
        ws0.append(['Продажі за інвойсами (без доставки), EUR', total_sales, f"Інвойсів: {len(inv_items)} · доставка {total_shipping_ignored:,.2f} EUR ігнор."])
        ws0.append(['Загальний потенційний попит, EUR', total_demand, 'Продажі + Упущена вигода'])
        ws0.append(['Частка упущеної вигоди, %', lost_share, 'Від загального потенційного попиту'])
        in_cat_val = round(sum(x['lost_value'] for x in ld_items if x['in_mayer_catalog'] == 'Так'), 2)
        not_cat_val = round(sum(x['lost_value'] for x in ld_items if x['in_mayer_catalog'] != 'Так'), 2)
        ws0.append(['Є в каталозі MAYER (Так), EUR', in_cat_val, f"{round(in_cat_val / total_lost * 100, 1) if total_lost else 0}% упущеної вигоди"])
        ws0.append(['Немає в каталозі MAYER (Ні), EUR', not_cat_val, f"{round(not_cat_val / total_lost * 100, 1) if total_lost else 0}% упущеної вигоди"])
        style_excel_worksheet(ws0, header_fill_hex="0F172A")
        ws0.column_dimensions['A'].width = 40
        ws0.column_dimensions['B'].width = 16
        ws0.column_dimensions['C'].width = 38
        ws0.column_dimensions['D'].width = 3
        for r_eur in (3, 4, 5, 7, 8):
            ws0.cell(row=r_eur, column=2).number_format = '#,##0.00'
        ws0.cell(row=6, column=2).number_format = '0.0'

        ws1 = wb.create_sheet(title='За групами запчастин')
        ws1.append(['Група запчастин', 'Запитів', 'К-сть шт.', 'Упущена вигода, EUR', 'Частка, %', 'Є в MAYER, EUR', 'Немає в MAYER, EUR'])
        grp_map = {}
        for x in ld_items:
            grp_map.setdefault(x['part_group'], []).append(x)
        sorted_grps_rep = sorted(grp_map.items(), key=lambda kv: (-sum(i['lost_value'] for i in kv[1]), kv[0]))
        for g_name, g_list in sorted_grps_rep:
            gv = round(sum(i['lost_value'] for i in g_list), 2)
            ws1.append([
                g_name, len(g_list), sum(i['quantity'] for i in g_list), gv,
                round(gv / total_lost * 100, 1) if total_lost else 0.0,
                round(sum(i['lost_value'] for i in g_list if i['in_mayer_catalog'] == 'Так'), 2),
                round(sum(i['lost_value'] for i in g_list if i['in_mayer_catalog'] != 'Так'), 2)
            ])
        ws1.append(['РАЗОМ', len(ld_items), sum(x['quantity'] for x in ld_items), total_lost, 100.0 if total_lost else 0.0, in_cat_val, not_cat_val])
        style_excel_worksheet(ws1, header_fill_hex="991B1B", currency_cols={4, 6, 7}, pct_cols={5}, int_cols={2, 3}, total_row_idx=len(sorted_grps_rep) + 2)

        ws2 = wb.create_sheet(title='По клієнтах')
        ws2.append(['Клієнт', 'Країна', 'Інвойсів', 'Продажі (Інвойси), EUR', 'Запитів дефіциту', 'Упущена вигода, EUR', 'Частка втрат, %'])
        cli_map = {}
        for x in ld_items:
            k = x['client_name']
            cli_map.setdefault(k, {'country': x['country'], 'inv_cnt': 0, 'sales': 0.0, 'ld_cnt': 0, 'lost': 0.0})
            cli_map[k]['ld_cnt'] += 1
            cli_map[k]['lost'] = round(cli_map[k]['lost'] + x['lost_value'], 2)
        for inv in inv_items:
            k = inv['client_name']
            cli_map.setdefault(k, {'country': inv['country'], 'inv_cnt': 0, 'sales': 0.0, 'ld_cnt': 0, 'lost': 0.0})
            cli_map[k]['inv_cnt'] += 1
            cli_map[k]['sales'] = round(cli_map[k]['sales'] + inv['goods_amount'], 2)
        sorted_cli_rep = sorted(cli_map.items(), key=lambda kv: (-(kv[1]['lost'] + kv[1]['sales']), kv[0]))
        for cname, st in sorted_cli_rep:
            tot_c = st['sales'] + st['lost']
            ws2.append([cname, st['country'], st['inv_cnt'], st['sales'], st['ld_cnt'], st['lost'], round(st['lost'] / tot_c * 100, 1) if tot_c > 0 else 0.0])
        ws2.append(['РАЗОМ', '', len(inv_items), total_sales, len(ld_items), total_lost, lost_share])
        style_excel_worksheet(ws2, header_fill_hex="1E3A5F", currency_cols={4, 6}, pct_cols={7}, int_cols={3, 5}, total_row_idx=len(sorted_cli_rep) + 2)

        ws3 = wb.create_sheet(title='По країнах')
        ws3.append(['Країна', 'Інвойсів', 'Продажі (Інвойси), EUR', 'Запитів дефіциту', 'К-сть шт.', 'Упущена вигода, EUR', 'Частка втрат, %'])
        ctry_map = {}
        for x in ld_items:
            k = x['country']
            ctry_map.setdefault(k, {'inv_cnt': 0, 'sales': 0.0, 'ld_cnt': 0, 'qty': 0, 'lost': 0.0})
            ctry_map[k]['ld_cnt'] += 1
            ctry_map[k]['qty'] += x['quantity']
            ctry_map[k]['lost'] = round(ctry_map[k]['lost'] + x['lost_value'], 2)
        for inv in inv_items:
            k = inv['country']
            ctry_map.setdefault(k, {'inv_cnt': 0, 'sales': 0.0, 'ld_cnt': 0, 'qty': 0, 'lost': 0.0})
            ctry_map[k]['inv_cnt'] += 1
            ctry_map[k]['sales'] = round(ctry_map[k]['sales'] + inv['goods_amount'], 2)
        sorted_ctry_rep = sorted(ctry_map.items(), key=lambda kv: (-kv[1]['lost'], -kv[1]['sales']))
        for cntry, st in sorted_ctry_rep:
            ws3.append([cntry, st['inv_cnt'], st['sales'], st['ld_cnt'], st['qty'], st['lost'], round(st['lost'] / total_lost * 100, 1) if total_lost else 0.0])
        ws3.append(['РАЗОМ', len(inv_items), total_sales, len(ld_items), sum(x['quantity'] for x in ld_items), total_lost, 100.0 if total_lost else 0.0])
        style_excel_worksheet(ws3, header_fill_hex="1E293B", currency_cols={3, 6}, pct_cols={7}, int_cols={2, 4, 5}, total_row_idx=len(sorted_ctry_rep) + 2)

        ws4 = wb.create_sheet(title='По брендах')
        ws4.append(['Бренд', 'Запитів', 'К-сть шт.', 'Упущена вигода, EUR', 'Частка, %', 'Є в MAYER, EUR', 'Немає в MAYER, EUR'])
        br_map = {}
        for x in ld_items:
            br_map.setdefault(x['brand'], []).append(x)
        sorted_br_rep = sorted(br_map.items(), key=lambda kv: (-sum(i['lost_value'] for i in kv[1]), kv[0]))
        for bname, blist in sorted_br_rep:
            bv = round(sum(i['lost_value'] for i in blist), 2)
            ws4.append([
                bname, len(blist), sum(i['quantity'] for i in blist), bv,
                round(bv / total_lost * 100, 1) if total_lost else 0.0,
                round(sum(i['lost_value'] for i in blist if i['in_mayer_catalog'] == 'Так'), 2),
                round(sum(i['lost_value'] for i in blist if i['in_mayer_catalog'] != 'Так'), 2)
            ])
        ws4.append(['РАЗОМ', len(ld_items), sum(x['quantity'] for x in ld_items), total_lost, 100.0 if total_lost else 0.0, in_cat_val, not_cat_val])
        style_excel_worksheet(ws4, header_fill_hex="7C2D12", currency_cols={4, 6, 7}, pct_cols={5}, int_cols={2, 3}, total_row_idx=len(sorted_br_rep) + 2)

        ws5 = wb.create_sheet(title='По місяцях')
        ws5.append(['Місяць', 'Інвойсів', 'Продажі (Інвойси), EUR', 'Запитів дефіциту', 'К-сть шт.', 'Упущена вигода, EUR'])
        m_map = {}
        for x in ld_items:
            k = x['month']
            m_map.setdefault(k, {'inv_cnt': 0, 'sales': 0.0, 'ld_cnt': 0, 'qty': 0, 'lost': 0.0})
            m_map[k]['ld_cnt'] += 1
            m_map[k]['qty'] += x['quantity']
            m_map[k]['lost'] = round(m_map[k]['lost'] + x['lost_value'], 2)
        for inv in inv_items:
            k = inv['month']
            m_map.setdefault(k, {'inv_cnt': 0, 'sales': 0.0, 'ld_cnt': 0, 'qty': 0, 'lost': 0.0})
            m_map[k]['inv_cnt'] += 1
            m_map[k]['sales'] = round(m_map[k]['sales'] + inv['goods_amount'], 2)
        sorted_m_rep = sorted(m_map.items())
        for m_k, st in sorted_m_rep:
            ws5.append([m_k, st['inv_cnt'], st['sales'], st['ld_cnt'], st['qty'], st['lost']])
        ws5.append(['РАЗОМ', len(inv_items), total_sales, len(ld_items), sum(x['quantity'] for x in ld_items), total_lost])
        style_excel_worksheet(ws5, header_fill_hex="0F766E", currency_cols={3, 6}, int_cols={2, 4, 5}, total_row_idx=len(sorted_m_rep) + 2)

        ws6 = wb.create_sheet(title='Інвойси')
        ws6.append(['Дата', '№ Інвойсу', 'Клієнт', 'Країна', 'Товари (у продажі), EUR', 'Доставка (ігнор.), EUR', 'Разом у PDF, EUR', 'Примітка'])
        for inv in inv_items:
            ws6.append([inv['date'], inv['invoice_number'], inv['client_name'], inv['country'], inv['goods_amount'], inv['shipping_amount'], inv['total_amount'], inv['note']])
        if inv_items:
            ws6.append(['РАЗОМ', f"Інвойсів: {len(inv_items)}", '', '', total_sales, total_shipping_ignored, round(sum(i['total_amount'] for i in inv_items), 2), ''])
        style_excel_worksheet(ws6, header_fill_hex="166534", currency_cols={5, 6, 7}, total_row_idx=(len(inv_items) + 2 if inv_items else None))

        # --- ВБУДОВАНІ РЕДАГОВАНІ ДІАГРАМИ НА ДАШБОРДІ (WS0) ТА ПРОФІЛЬНИХ АРКУШАХ ---
        # 1. Динаміка по місяцях: Продажі vs Упущена вигода
        if sorted_m_rep:
            m_end = 1 + len(sorted_m_rep)
            add_excel_bar_chart(
                ws0, 'A11', 'Динаміка по місяцях: Продажі (Інвойси) vs Упущена вигода (EUR)',
                ws5, cat_col=1, val_cols=[3, 6], min_row=2, max_row=m_end,
                chart_type="col", grouping="clustered", colors=["16A34A", "DC2626"], width=18.0, height=10.5
            )
            add_excel_bar_chart(
                ws5, 'H2', 'Динаміка по місяцях: Продажі vs Упущена вигода (EUR)',
                ws5, cat_col=1, val_cols=[3, 6], min_row=2, max_row=m_end,
                chart_type="col", grouping="clustered", colors=["16A34A", "DC2626"], width=18.0, height=10.5
            )

        # 2. Упущена вигода по країнах (тільки країни з втратами > 0, ТОП-10)
        ctry_with_lost = [c for c in sorted_ctry_rep if c[1]['lost'] > 0]
        if ctry_with_lost:
            c_end = 1 + min(len(ctry_with_lost), 10)
            add_excel_pie_chart(
                ws0, 'E11', 'Упущена вигода по країнах (EUR)',
                ws3, cat_col=1, val_col=6, min_row=2, max_row=c_end, doughnut=True, width=15.5, height=10.5
            )
            add_excel_pie_chart(
                ws3, 'I2', 'Упущена вигода по країнах (EUR)',
                ws3, cat_col=1, val_col=6, min_row=2, max_row=c_end, doughnut=True, width=16.0, height=10.5
            )

        # 3. Упущена вигода за групами запчастин (Є в MAYER vs Немає)
        if sorted_grps_rep and total_lost > 0:
            g_end = 1 + min(len(sorted_grps_rep), 12)
            add_excel_bar_chart(
                ws0, 'A33', 'Упущена вигода за групами запчастин (Є в MAYER vs Немає)',
                ws1, cat_col=1, val_cols=[6, 7], min_row=2, max_row=g_end,
                chart_type="bar", grouping="stacked", colors=["16A34A", "F59E0B"], width=18.0, height=11.5
            )
            add_excel_bar_chart(
                ws1, 'I2', 'Групи запчастин: Є в MAYER vs Немає (EUR)',
                ws1, cat_col=1, val_cols=[6, 7], min_row=2, max_row=g_end,
                chart_type="bar", grouping="stacked", colors=["16A34A", "F59E0B"], width=18.5, height=11.5
            )

        # 4. ТОП-10 клієнтів: Продажі vs Упущена вигода
        if sorted_cli_rep:
            cli_end = 1 + min(len(sorted_cli_rep), 10)
            add_excel_bar_chart(
                ws0, 'E33', 'ТОП-10 клієнтів: Продажі (Інвойси) vs Упущена вигода (EUR)',
                ws2, cat_col=1, val_cols=[4, 6], min_row=2, max_row=cli_end,
                chart_type="bar", grouping="clustered", colors=["16A34A", "DC2626"], width=17.5, height=11.5
            )
            add_excel_bar_chart(
                ws2, 'I2', 'ТОП-10 клієнтів: Продажі vs Упущена вигода (EUR)',
                ws2, cat_col=1, val_cols=[4, 6], min_row=2, max_row=cli_end,
                chart_type="bar", grouping="clustered", colors=["16A34A", "DC2626"], width=18.0, height=11.5
            )

        # 5. Профільна діаграма по брендах на аркуші «По брендах»
        if sorted_br_rep and total_lost > 0:
            b_end = 1 + min(len(sorted_br_rep), 12)
            add_excel_bar_chart(
                ws4, 'I2', 'Упущена вигода по брендах техніки (Є в MAYER vs Немає)',
                ws4, cat_col=1, val_cols=[6, 7], min_row=2, max_row=b_end,
                chart_type="bar", grouping="stacked", colors=["16A34A", "F59E0B"], width=17.5, height=10.5
            )

    output.seek(0)
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Mayer_CRM_Analytics_Report_{datetime.now().strftime("%Y-%m-%d_%H%M")}.xlsx'
    )

@app.route('/client/<int:client_id>', methods=['GET', 'POST'])
@login_required
def client_detail(client_id):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=DictCursor)
    
    if request.method == 'POST':
        result_text = request.form.get('result')
        author = request.form.get('author', 'Продажі') 
        contact_type = request.form.get('contact_type', 'call')
        
        type_tags = {
            'call': '[📞 Дзвінок] ',
            'unanswered': '[📵 Недодзвон] ',
            'visit': '[🚗 Візит] ',
            'email': '[✉️ Лист] '
        }
        prefix = type_tags.get(contact_type, '')
        
        if result_text:
            final_text = f"{prefix}{result_text}"
            current_date = datetime.now().strftime("%Y-%m-%d %H:%M")
            cursor.execute(
                "INSERT INTO negotiations (client_id, date, result, author) VALUES (%s, %s, %s, %s)",
                (client_id, current_date, final_text, author)
            )
            conn.commit()
        return redirect(url_for('client_detail', client_id=client_id))
        
    cursor.execute("SELECT * FROM clients WHERE id = %s", (client_id,))
    raw_client = cursor.fetchone()
    
    client = dict(raw_client) if raw_client else {}
    fields_to_check = ['buyer_type', 'acquisition_channel', 'created_at', 'brands', 'website', 'country', 'address', 
                       'contact_person', 'position', 'phone', 'email', 
                       'contact_person_2', 'position_2', 'phone_2', 'email_2', 
                       'interest_level', 'next_event_date', 'next_event_type', 'mayer_reg', 'whatsapp_1', 'whatsapp_2',
                       'is_active', 'deactivation_reason', 'deal_stage', 'aftermarket_companies', 'eima_meeting',
                       'promo_offer_brand', 'promo_offer_part', 'manual_abc']
    for field in fields_to_check:
        if field not in client or client[field] is None:
            if field == 'interest_level':
                client[field] = 'не опрацьовано'
            elif field == 'deal_stage':
                client[field] = 'none'
            elif field == 'mayer_reg':
                client[field] = 'Ні'
            elif field == 'is_active':
                client[field] = True
            else:
                client[field] = ''
    
    cursor.execute("SELECT COUNT(*), COALESCE(SUM(actual_amount), 0) FROM sales_plans WHERE client_id = %s AND actual_amount > 0", (client_id,))
    deal_stats_row = cursor.fetchone()
    sp_deal_count = int(deal_stats_row[0]) if deal_stats_row else 0
    cursor.execute("SELECT COUNT(*) FROM client_invoices WHERE client_id = %s AND COALESCE(goods_amount, 0) > 0", (client_id,))
    inv_deal_count = int(cursor.fetchone()[0] or 0)
    auto_deal_count = inv_deal_count if inv_deal_count > 0 else sp_deal_count
    raw_cd_manual_deals = client.get('manual_deals_count')
    if raw_cd_manual_deals is not None and str(raw_cd_manual_deals).strip() != '':
        deal_count = int(raw_cd_manual_deals)
        is_manual_deals = True
    else:
        deal_count = auto_deal_count
        is_manual_deals = False
    deal_total_sum = float(deal_stats_row[1]) if deal_stats_row else 0.0

    cursor.execute("SELECT * FROM negotiations WHERE client_id = %s ORDER BY id DESC", (client_id,))
    history = cursor.fetchall()

    cursor.execute("SELECT * FROM lost_demand WHERE client_id = %s ORDER BY id DESC", (client_id,))
    raw_client_ld = cursor.fetchall()
    client_lost_demand = []
    for ld in raw_client_ld:
        ld_item = dict(ld)
        q_i = int(ld_item.get('quantity') or 0)
        p_f = round(float(ld_item.get('price') or 0.0), 2)
        in_c = normalize_yes_no(ld_item.get('in_mayer_catalog'))
        wh_ua = normalize_yes_no(ld_item.get('warehouse_ukraine')) if in_c == 'Так' else 'Ні'
        p_src = str(ld_item.get('price_source') or '').strip()
        m_type = normalize_manufacturer_type(ld_item.get('manufacturer_type'))
        p_grp = str(ld_item.get('part_group') or '').strip()
        m_model = str(ld_item.get('machine_model_part_type') or '').strip()
        ld_item['quantity'] = q_i
        ld_item['price'] = p_f
        ld_item['in_mayer_catalog'] = in_c
        ld_item['warehouse_ukraine'] = wh_ua
        ld_item['price_source'] = p_src
        ld_item['manufacturer_type'] = m_type
        ld_item['part_group'] = p_grp
        ld_item['machine_model_part_type'] = m_model
        ld_item['lost_value'] = round(q_i * p_f, 2)
        client_lost_demand.append(ld_item)

    cursor.execute("""
        SELECT next_event_date, COUNT(*) 
        FROM clients 
        WHERE next_event_date IS NOT NULL AND next_event_date != '' AND is_active IS NOT FALSE
        GROUP BY next_event_date
    """)
    events_by_date = dict(cursor.fetchall())
    json_events_by_date = json.dumps(events_by_date, ensure_ascii=False)

    cursor.execute("SELECT id, name, subject, body_html FROM email_templates ORDER BY id ASC")
    email_templates_raw = cursor.fetchall()
    email_templates = [
        {
            'id': int(t['id']),
            'name': t['name'],
            'subject': t['subject'],
            'body_html': t['body_html']
        }
        for t in email_templates_raw
    ]
    json_email_templates = json.dumps(email_templates, ensure_ascii=False)

    cursor.execute("SELECT * FROM client_invoices WHERE client_id = %s ORDER BY invoice_date DESC, id DESC", (client_id,))
    raw_invoices = cursor.fetchall()
    cursor.execute("SELECT * FROM client_invoice_items WHERE client_id = %s ORDER BY invoice_id DESC, item_no ASC, id ASC", (client_id,))
    raw_inv_items = cursor.fetchall()

    ld_oem_set = {normalize_oem_article(x.get('article')) for x in client_lost_demand if x.get('article')}
    items_by_inv = {}
    for it in raw_inv_items:
        it_d = dict(it)
        it_d['quantity'] = float(it_d.get('quantity') or 0)
        it_d['unit_price'] = round(float(it_d.get('unit_price') or 0), 2)
        it_d['amount'] = round(float(it_d.get('amount') or 0), 2)
        it_d['in_lost_demand'] = bool(it_d.get('oem_article') and it_d['oem_article'] in ld_oem_set)
        items_by_inv.setdefault(int(it_d['invoice_id']), []).append(it_d)

    client_invoices = []
    invoices_total_sum = 0.0
    invoices_goods_sum = 0.0
    invoices_shipping_sum = 0.0
    for inv in raw_invoices:
        inv_d = dict(inv)
        t_a = round(float(inv_d.get('total_amount') or 0), 2)
        g_a = round(float(inv_d.get('goods_amount') or 0), 2)
        s_a = round(float(inv_d.get('shipping_amount') or 0), 2)
        inv_d['total_amount'] = t_a
        inv_d['goods_amount'] = g_a
        inv_d['shipping_amount'] = s_a
        inv_d['items'] = items_by_inv.get(int(inv_d['id']), [])
        invoices_total_sum = round(invoices_total_sum + t_a, 2)
        invoices_goods_sum = round(invoices_goods_sum + g_a, 2)
        invoices_shipping_sum = round(invoices_shipping_sum + s_a, 2)
        client_invoices.append(inv_d)

    client_lost_total = round(sum(float(x.get('lost_value') or 0) for x in client_lost_demand), 2)

    abc_map, _, _ = calculate_clients_abc(conn, metric='actual')
    client_abc = abc_map.get(client_id, {'category': 'none', 'share_pct': 0.0, 'rank': None, 'amount': 0.0})

    cursor.close()
    conn.close()
    return render_template(
        'client.html', 
        client=client, 
        history=history, 
        client_lost_demand=client_lost_demand,
        client_invoices=client_invoices,
        invoices_total_sum=invoices_total_sum,
        invoices_goods_sum=invoices_goods_sum,
        invoices_shipping_sum=invoices_shipping_sum,
        client_lost_total=client_lost_total,
        part_groups_presets=LOST_DEMAND_PART_GROUPS,
        json_events_by_date=json_events_by_date,
        deal_count=deal_count,
        auto_deal_count=auto_deal_count,
        is_manual_deals=is_manual_deals,
        deal_total_sum=deal_total_sum,
        banners=get_available_banners(),
        prices=get_available_prices(),
        email_templates=email_templates,
        json_email_templates=json_email_templates,
        client_abc=client_abc,
        today_date=datetime.now().strftime("%Y-%m-%d")
    )

@app.route('/edit_negotiation/<int:neg_id>', methods=['POST'])
@login_required
def edit_negotiation(neg_id):
    client_id = request.form.get('client_id')
    result_text = request.form.get('result')
    if result_text:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE negotiations SET result = %s WHERE id = %s", (result_text, neg_id))
        conn.commit()
        cursor.close()
        conn.close()
    return redirect(url_for('client_detail', client_id=client_id))

@app.route('/delete_negotiation/<int:neg_id>', methods=['POST'])
@login_required
def delete_negotiation(neg_id):
    client_id = request.form.get('client_id')
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM negotiations WHERE id = %s", (neg_id,))
        conn.commit()
    except Exception as e:
        print(f"❌ Помилка видалення активності з бази: {str(e)}")
        conn.rollback()
    finally:
        cursor.close()
        conn.close()
        
    return redirect(url_for('client_detail', client_id=client_id))

@app.route('/export_excel')
@admin_required
def export_excel():
    search_name = request.args.get('search_name', '').strip()
    buyer_type = request.args.get('buyer_type', '').strip()
    acquisition_channel = request.args.get('acquisition_channel', '').strip()
    countries_param = request.args.get('countries', '').strip()
    interest_filter = request.args.get('interest', '').strip()
    deal_stage = request.args.get('deal_stage', '').strip()
    mayer_reg = request.args.get('mayer_reg', '').strip()
    eima_filter = request.args.get('eima', '').strip()
    promo_brand = request.args.get('promo_brand', '').strip()
    promo_part = request.args.get('promo_part', '').strip()
    last_activity_text = request.args.get('last_activity', '').strip()
    next_event_type = request.args.get('next_event_type', '').strip()
    status_view = request.args.get('status_view', 'active').strip()
    abc_mode = request.args.get('abc_mode', 'auto').strip().lower()
    abc_filter = request.args.get('abc', '').strip().lower()

    conn = get_db_connection()
    
    query = """
        SELECT c.id AS "_client_id",
               c.manual_abc AS "_manual_abc",
               c.name AS "Назва компанії", 
               c.created_at AS "Дата додавання в базу",
               c.interest_level AS "Зацікавленість", 
               CASE 
                   WHEN c.deal_stage = 'request' THEN '1. Запит на підбір запчастин'
                   WHEN c.deal_stage = 'kp_sent' THEN '2. КП надіслано'
                   WHEN c.deal_stage = 'invoice_sent' THEN '3. Рахунок надіслано'
                   WHEN c.deal_stage = 'paid' THEN '4. Оплачено'
                   WHEN c.deal_stage = 'shipped' THEN '5. Відвантажено'
                   WHEN c.deal_stage = 'refused' THEN 'Відмова'
                   ELSE 'Немає активної угоди'
               END AS "Етап угоди",
               c.buyer_type AS "Тип покупця", 
               c.acquisition_channel AS "Канал залучення",
               c.mayer_reg AS "Реєстрація MAYER PRO",
               c.brands AS "Пріоритетні бренди",
               c.aftermarket_companies AS "Aftermarket оператори",
               c.website AS "Веб-сайт", 
               c.eima_meeting AS "Зустріч EIMA",
               c.promo_offer_brand AS "Цільова КП (Бренд)",
               c.promo_offer_part AS "Цільова КП (Артикул)",
               c.country AS "Країна", 
               c.address AS "Адреса",
               c.contact_person AS "Контактна особа 1", 
               c.position AS "Посада 1", 
               c.phone AS "Телефон 1", 
               c.whatsapp_1 AS "WhatsApp 1", 
               c.email AS "Email 1",
               c.contact_person_2 AS "Контактна особа 2", 
               c.position_2 AS "Посада 2", 
               c.phone_2 AS "Телефон 2", 
               c.whatsapp_2 AS "WhatsApp 2", 
               c.email_2 AS "Email 2",
               c.next_event_date AS "Дата наступної події", 
               c.next_event_type AS "Вид наступної події",
               CASE WHEN c.is_active IS FALSE THEN 'Деактивовано (Архів)' ELSE 'Активний' END AS "Статус клієнта",
               c.deactivation_reason AS "Причина деактивації",
               COALESCE(string_agg(n.date || ' [' || n.author || ']: ' || n.result, E'\n'), 'Історія розмов порожня') AS "Опис розмов та активностей"
        FROM clients c 
        LEFT JOIN negotiations n ON c.id = n.client_id
        WHERE 1=1
    """
    params = []

    if status_view == 'active':
        query += " AND c.is_active IS NOT FALSE"
    elif status_view == 'archived':
        query += " AND c.is_active IS FALSE"

    if search_name:
        query += " AND (LOWER(c.name) LIKE LOWER(%s) OR LOWER(c.contact_person) LIKE LOWER(%s) OR LOWER(c.phone) LIKE LOWER(%s) OR LOWER(c.email) LIKE LOWER(%s))"
        params.extend([f"%{search_name}%", f"%{search_name}%", f"%{search_name}%", f"%{search_name}%"])

    if buyer_type:
        query += " AND LOWER(c.buyer_type) = LOWER(%s)"
        params.append(buyer_type)

    if acquisition_channel:
        if acquisition_channel == 'none':
            query += " AND (c.acquisition_channel IS NULL OR c.acquisition_channel = '')"
        else:
            query += " AND LOWER(c.acquisition_channel) = LOWER(%s)"
            params.append(acquisition_channel)

    if countries_param:
        countries_list = [c.strip().lower() for c in countries_param.split(',') if c.strip()]
        if countries_list:
            placeholders = ', '.join(['%s'] * len(countries_list))
            query += f" AND LOWER(c.country) IN ({placeholders})"
            params.extend(countries_list)

    if interest_filter:
        query += " AND c.interest_level = %s"
        params.append(interest_filter)

    if deal_stage:
        query += " AND LOWER(COALESCE(c.deal_stage, 'none')) = LOWER(%s)"
        params.append(deal_stage)

    if mayer_reg:
        query += " AND c.mayer_reg = %s"
        params.append(mayer_reg)

    if eima_filter == 'так':
        query += " AND c.eima_meeting IS NOT NULL AND c.eima_meeting != ''"

    if promo_brand:
        if promo_brand == 'any_offer':
            query += " AND ((c.promo_offer_brand IS NOT NULL AND c.promo_offer_brand != '') OR (c.promo_offer_part IS NOT NULL AND c.promo_offer_part != ''))"
        elif promo_brand == 'no_offer':
            query += " AND (c.promo_offer_brand IS NULL OR c.promo_offer_brand = '') AND (c.promo_offer_part IS NULL OR c.promo_offer_part = '')"
        else:
            query += " AND LOWER(c.promo_offer_brand) = LOWER(%s)"
            params.append(promo_brand)

    if promo_part:
        query += " AND LOWER(c.promo_offer_part) LIKE LOWER(%s)"
        params.append(f"%{promo_part}%")

    if next_event_type:
        if next_event_type == 'no_event':
            query += " AND (c.next_event_date IS NULL OR c.next_event_date = '')"
        else:
            query += " AND c.next_event_type = %s"
            params.append(next_event_type)

    query += " GROUP BY c.id"

    if last_activity_text:
        query += " HAVING (LOWER(COALESCE(string_agg(n.date || ' ' || n.result, ' '), '')) LIKE LOWER(%s))"
        params.append(f"%{last_activity_text}%")

    query += " ORDER BY c.name ASC"
    
    df = pd.read_sql(query, conn, params=params if params else None)
    abc_map, _, _ = calculate_clients_abc(conn, metric='actual')
    conn.close()

    if not df.empty:
        auto_series = df['_client_id'].map(lambda cid: abc_map.get(int(cid), {}).get('category', 'none'))
        manual_series = df['_manual_abc'].fillna('').astype(str).str.strip().str.upper().map(lambda v: v if v in ('A', 'B', 'C') else '')
        rev_series = df['_client_id'].map(lambda cid: abc_map.get(int(cid), {}).get('amount', 0.0))

        df.insert(3, 'ABC (Авто)', auto_series.replace({'none': 'Без оплат'}))
        df.insert(4, 'ABC (Потенціал)', manual_series.replace({'': 'Не задано'}))
        df.insert(5, 'Фактично оплачено (EUR)', rev_series)

        if abc_filter:
            if abc_mode == 'manual':
                if abc_filter == 'none':
                    df = df[manual_series == '']
                else:
                    df = df[manual_series == abc_filter.upper()]
            else:
                if abc_filter == 'none':
                    df = df[auto_series == 'none']
                else:
                    df = df[auto_series == abc_filter.upper()]

    df = df.drop(columns=['_client_id', '_manual_abc'], errors='ignore')
    
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Клієнти та розмови')
        style_excel_worksheet(
            writer.sheets['Клієнти та розмови'],
            header_fill_hex="0F172A",
            currency_cols={6}
        )
    output.seek(0)
    
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Mayer_CRM_Clients_Base_{datetime.now().strftime("%Y-%m-%d_%H%M")}.xlsx'
    )


@app.route('/set_manual_abc/<int:client_id>', methods=['POST'])
@login_required
def set_manual_abc(client_id):
    data = request.get_json(silent=True) or {}
    val = str(data.get('manual_abc', '') or '').strip().upper()
    if val not in ('A', 'B', 'C', ''):
        return jsonify({'success': False, 'message': 'Некоректна категорія ABC.'}), 400
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE clients SET manual_abc = %s WHERE id = %s", (val, client_id))
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'client_id': client_id, 'manual_abc': val})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Помилка збереження: {str(e)}'}), 500


@app.route('/set_manual_deals/<int:client_id>', methods=['POST'])
@login_required
def set_manual_deals(client_id):
    data = request.get_json(silent=True) or {}
    raw_val = data.get('manual_deals_count')
    if raw_val is None or str(raw_val).strip() == '':
        val = None
    else:
        try:
            val = int(raw_val)
            if val < 0 or val > 100000:
                return jsonify({'success': False, 'message': 'Кількість угод має бути від 0 до 100000.'}), 400
        except Exception:
            return jsonify({'success': False, 'message': 'Введіть коректне ціле число.'}), 400

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE clients SET manual_deals_count = %s WHERE id = %s", (val, client_id))
        conn.commit()
        cursor.close()
        conn.close()
        return jsonify({'success': True, 'client_id': client_id, 'manual_deals_count': val})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Помилка збереження: {str(e)}'}), 500


@app.route('/export_abc_excel')
@login_required
def export_abc_excel():
    mode = request.args.get('mode', 'auto').strip().lower()
    metric = request.args.get('metric', 'actual').strip().lower()
    month_filter = request.args.get('month', '').strip()
    year_filter = request.args.get('year', '').strip()
    country_filter = request.args.get('country', '').strip()
    countries_filter = request.args.get('countries', '').strip()
    buyer_type_filter = request.args.get('buyer_type', '').strip()
    channel_filter = request.args.get('channel', '').strip()
    interest_filter = request.args.get('interest', '').strip()
    deal_stage_filter = request.args.get('deal_stage', '').strip()
    brand_filter = request.args.get('brand', '').strip()
    group_filter = request.args.get('group', '').strip()
    search_filter = request.args.get('search', '').strip().lower()
    status_filter = request.args.get('status', 'all').strip().lower()
    include_zero = request.args.get('include_zero', '0') == '1'
    only_growth = request.args.get('only_growth', '0') == '1'

    try:
        th_a = float(request.args.get('th_a', 80))
        th_b = float(request.args.get('th_b', 95))
    except Exception:
        th_a, th_b = 80.0, 95.0

    conn = get_db_connection()
    _, abc_list, grand_total = calculate_clients_abc(
        conn,
        metric=metric,
        month_filter=month_filter,
        year_filter=year_filter,
        country_filter=country_filter,
        countries_filter=countries_filter,
        buyer_type_filter=buyer_type_filter,
        channel_filter=channel_filter,
        interest_filter=interest_filter,
        deal_stage_filter=deal_stage_filter,
        brand_filter=brand_filter,
        status_filter=status_filter,
        threshold_a=th_a,
        threshold_b=th_b
    )
    conn.close()

    def is_growth_opportunity(item):
        m = item['manual_abc']
        a = item['category']
        return (m == 'A' and a in ('C', 'none')) or (m == 'B' and a == 'none')

    recs = {
        'A': 'Ключовий клієнт: персональний супровід, пріоритет складу, спец. умови',
        'B': 'Потенціал росту: крос-продажі, розширення асортименту, переведення в A',
        'C': 'Стандартні умови: автоматизовані розсилки, оптимізація витрат часу',
        'none': 'Без оплат / не розмічено: кваліфікація або реактивація'
    }

    if mode == 'manual':
        order_map = {'A': 0, 'B': 1, 'C': 2, '': 3}
        abc_list.sort(key=lambda x: (order_map.get(x['manual_abc'], 3), -x['amount'], -x['deals_count'], x['name'].lower()))

    filtered_items = []
    for item in abc_list:
        active_cat = item['manual_abc'] if mode == 'manual' else item['category']
        active_key = active_cat if active_cat in ('A', 'B', 'C') else 'none'

        if only_growth and not is_growth_opportunity(item):
            continue
        if group_filter and active_key != group_filter:
            continue
        if not include_zero and not group_filter and not only_growth and active_key == 'none':
            continue
        if search_filter:
            hay = f"{item['name']} {item['country']} {item['acquisition_channel']}".lower()
            if search_filter not in hay:
                continue
        filtered_items.append((item, active_key))

    rows_detail = []
    for idx, (item, active_key) in enumerate(filtered_items, 1):
        rows_detail.append({
            '№': idx if mode == 'manual' else (item['rank'] or '-'),
            'Назва компанії': item['name'],
            'Канал залучення': item['acquisition_channel'] or 'Не вказано',
            'Статус': 'Активний' if item['is_active'] else 'Архів',
            'Країна': item['country'],
            'Тип клієнта': item['buyer_type'],
            'К-сть угод': item['deals_count'],
            'Джерело угод': 'Вручну' if item['is_manual_deals'] else 'Авто',
            'Сума (EUR)': item['amount'],
            'Середній чек (EUR)': item['avg_check'],
            'Частка рейтингу (%)': item['share_pct'],
            'Накопичена частка (%)': item['cum_pct'],
            'ABC (Авто)': 'Без даних' if item['category'] == 'none' else item['category'],
            'ABC (Потенціал)': item['manual_abc'] if item['manual_abc'] else 'Не задано',
            'Точка росту': '🔥 Потенціал росту' if is_growth_opportunity(item) else '',
            'Рекомендація': recs[active_key]
        })

    # Зведена статистика за відфільтрованою вибіркою
    summary_source = [x[0] for x in filtered_items]
    filtered_grand_total = sum(x['amount'] for x in summary_source)
    total_deals_all = sum(x['deals_count'] for x in summary_source)

    if mode == 'manual':
        total_marked = sum(1 for x in summary_source if x['manual_abc'] in ('A', 'B', 'C'))
        summary_defs = [
            ('A', 'Потенціал A (VIP / Стратегічні)'),
            ('B', 'Потенціал B (Середній / Ріст)'),
            ('C', 'Потенціал C (Базовий)'),
            ('', 'Не розмічено')
        ]
        summary_rows = []
        for grp, label in summary_defs:
            grp_items = [x for x in summary_source if x['manual_abc'] == grp]
            grp_sum = round(sum(x['amount'] for x in grp_items), 2)
            grp_deals = sum(x['deals_count'] for x in grp_items)
            summary_rows.append({
                'Сегмент (Ручний потенціал)': label,
                'К-сть клієнтів': len(grp_items),
                '% від розмічених': round((len(grp_items) / total_marked * 100), 1) if (total_marked and grp != '') else 0.0,
                'Угод': grp_deals,
                'Сума (EUR)': grp_sum,
                'Частка виручки (%)': round((grp_sum / filtered_grand_total * 100), 1) if filtered_grand_total else 0.0
            })
    else:
        total_ranked = sum(1 for x in summary_source if x['category'] != 'none')
        summary_defs = [
            ('A', f'Група A (до {th_a:.0f}%)'),
            ('B', f'Група B ({th_a:.0f}–{th_b:.0f}%)'),
            ('C', f'Група C ({th_b:.0f}–100%)'),
            ('none', 'Поза рейтингом (0)')
        ]
        summary_rows = []
        for grp, label in summary_defs:
            grp_items = [x for x in summary_source if x['category'] == grp]
            grp_sum = round(sum(x['amount'] for x in grp_items), 2)
            grp_deals = sum(x['deals_count'] for x in grp_items)
            summary_rows.append({
                'Сегмент (Авто Парето)': label,
                'К-сть клієнтів': len(grp_items),
                '% від ранжованих': round((len(grp_items) / total_ranked * 100), 1) if (total_ranked and grp != 'none') else 0.0,
                'Угод': grp_deals,
                '% угод': round((grp_deals / total_deals_all * 100), 1) if total_deals_all else 0.0,
                'Сума (EUR)': grp_sum,
                'Частка виручки (%)': round((grp_sum / filtered_grand_total * 100), 1) if filtered_grand_total else 0.0
            })

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df_detail = pd.DataFrame(rows_detail)
        if df_detail.empty:
            df_detail = pd.DataFrame(columns=[
                '№', 'Назва компанії', 'Канал залучення', 'Статус', 'Країна', 'Тип клієнта',
                'К-сть угод', 'Джерело угод', 'Сума (EUR)', 'Середній чек (EUR)',
                'Частка рейтингу (%)', 'Накопичена частка (%)', 'ABC (Авто)', 'ABC (Потенціал)',
                'Точка росту', 'Рекомендація'
            ])
        df_detail.to_excel(writer, index=False, sheet_name='ABC-аналіз клієнтів')
        df_sum = pd.DataFrame(summary_rows)
        df_sum.to_excel(writer, index=False, sheet_name='Зведена статистика')

        style_excel_worksheet(
            writer.sheets['ABC-аналіз клієнтів'],
            header_fill_hex="1E3A5F",
            currency_cols={9, 10},
            pct_cols={11, 12},
            int_cols={7}
        )
        ws_abc_detail = writer.sheets['ABC-аналіз клієнтів']
        ws_abc_sum = writer.sheets['Зведена статистика']
        if mode == 'manual':
            style_excel_worksheet(
                ws_abc_sum,
                header_fill_hex="1E3A5F",
                currency_cols={5},
                pct_cols={3, 6},
                int_cols={2, 4}
            )
            abc_sum_col = 5
        else:
            style_excel_worksheet(
                ws_abc_sum,
                header_fill_hex="1E3A5F",
                currency_cols={6},
                pct_cols={3, 5, 7},
                int_cols={2, 4}
            )
            abc_sum_col = 6

        if summary_rows:
            sum_end = 1 + len(summary_rows)
            if filtered_grand_total > 0:
                add_excel_bar_chart(
                    ws_abc_sum, 'A8', 'Виручка за сегментами ABC (EUR)',
                    ws_abc_sum, cat_col=1, val_cols=[abc_sum_col], min_row=2, max_row=sum_end,
                    chart_type="col", grouping="clustered", colors=["16A34A"], width=15.5, height=9.5
                )
            if len(summary_source) > 0:
                add_excel_pie_chart(
                    ws_abc_sum, 'E8', 'Кількість клієнтів за сегментами ABC',
                    ws_abc_sum, cat_col=1, val_col=2, min_row=2, max_row=sum_end,
                    doughnut=True, width=14.5, height=9.5
                )

        if rows_detail and filtered_grand_total > 0:
            top_abc_cnt = min(sum(1 for r in rows_detail if (r.get('Сума (EUR)') or 0) > 0), 15)
            if top_abc_cnt > 0:
                add_excel_bar_chart(
                    ws_abc_detail, 'R2', 'ТОП-15 клієнтів за сумою (EUR)',
                    ws_abc_detail, cat_col=2, val_cols=[9], min_row=2, max_row=1 + top_abc_cnt,
                    chart_type="bar", grouping="clustered", colors=["2563EB"], width=17.0, height=11.5
                )
    output.seek(0)

    metric_tags = {'actual': 'Fact', 'planned': 'Plan', 'deals': 'Deals', 'combined': 'Combined'}
    mode_tag = 'Manual' if mode == 'manual' else metric_tags.get(metric, 'Fact')
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Mayer_CRM_ABC_{mode_tag}_{datetime.now().strftime("%Y-%m-%d")}.xlsx'
    )
# ==============================================================================
# ПРИХОВАНА ПАНЕЛЬ АДМІНІСТРАТОРА (ДОСТУПНА ЛИШЕ ЗА СЕКРЕТНИМ URL + ОКРЕМИМ ПАРОЛЕМ)
# ==============================================================================

_ADMIN_LOGIN_HTML = """<!DOCTYPE html>
<html lang="uk">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Адмін-доступ</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #0f172a; min-height: 100vh; display: flex; align-items: center; justify-content: center; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
        .vault-card { width: 100%; max-width: 390px; background: #1e293b; border: 1px solid #334155; border-radius: 12px; color: #f8fafc; }
        .form-control { background: #0f172a; border: 1px solid #475569; color: #f8fafc; }
        .form-control:focus { background: #0f172a; color: #fff; border-color: #ef4444; box-shadow: 0 0 0 0.2rem rgba(239,68,68,.25); }
    </style>
</head>
<body>
    <div class="vault-card p-4 shadow-lg">
        <div class="text-center mb-3">
            <div class="fs-2 mb-1">🔐</div>
            <h5 class="fw-bold mb-1">Закрита панель власника</h5>
            <div class="small text-secondary">Окремий доступ до вивантаження бази клієнтів</div>
        </div>
        {% if error %}
        <div class="alert alert-danger py-2 px-3 small mb-3">{{ error }}</div>
        {% endif %}
        <form method="POST" autocomplete="off">
            <div class="mb-3">
                <label class="form-label small text-secondary fw-semibold mb-1">Логін адміністратора</label>
                <input type="text" name="username" class="form-control form-control-sm" autocomplete="off" required autofocus>
            </div>
            <div class="mb-3">
                <label class="form-label small text-secondary fw-semibold mb-1">Пароль адміністратора</label>
                <input type="password" name="password" class="form-control form-control-sm" autocomplete="new-password" required>
            </div>
            <button type="submit" class="btn btn-danger btn-sm w-100 fw-bold py-2">Увійти в панель</button>
        </form>
    </div>
</body>
</html>"""


_ADMIN_PANEL_HTML = """<!DOCTYPE html>
<html lang="uk">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>MAYER PRO — Панель власника</title>
    <style id="admin-auth-cloak">html{visibility:hidden!important}</style>
    <script>
    (function(){
        var t = {{ admin_tab_token | tojson }};
        var logoutUrl = {{ admin_logout_url | tojson }};
        try {
            if (sessionStorage.getItem("crm_admin_tab_token") !== t) {
                window.location.replace(logoutUrl);
                return;
            }
        } catch(e) {}
        var s = document.getElementById("admin-auth-cloak");
        if (s) s.remove();
    })();
    window.addEventListener("pageshow", function(ev){
        if (ev.persisted) {
            try {
                if (sessionStorage.getItem("crm_admin_tab_token") !== {{ admin_tab_token | tojson }}) {
                    window.location.replace({{ admin_logout_url | tojson }});
                }
            } catch(e) { window.location.replace({{ admin_logout_url | tojson }}); }
        }
    });
    </script>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.css" rel="stylesheet">
    <style>
        body { background: #f1f5f9; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
        .topbar { background: #0f172a; color: #fff; }
        .stat-card { border-radius: 10px; border: none; border-left: 4px solid #0f172a; }
    </style>
</head>
<body>
    <nav class="topbar py-2.5 px-4 d-flex justify-content-between align-items-center shadow-sm mb-4">
        <div class="d-flex align-items-center gap-2">
            <span class="badge bg-danger">OWNER ONLY</span>
            <span class="fw-bold">🔐 Прихована панель адміністратора MAYER PRO CRM</span>
        </div>
        <div class="d-flex align-items-center gap-2">
            <a href="/" class="btn btn-sm btn-outline-light">← До CRM</a>
            <form method="POST" action="{{ admin_logout_url }}" class="m-0">
                <button type="submit" class="btn btn-sm btn-danger fw-bold">🚪 Вийти</button>
            </form>
        </div>
    </nav>

    <div class="container pb-5" style="max-width: 1050px;">
        <div class="row g-3 mb-4">
            <div class="col-md-3 col-6">
                <div class="card stat-card shadow-sm p-3" style="border-left-color: #16a34a;">
                    <div class="small text-muted fw-bold text-uppercase" style="font-size:0.7rem;">Активні клієнти</div>
                    <div class="fs-3 fw-bold text-success">{{ stats.active_clients }}</div>
                </div>
            </div>
            <div class="col-md-3 col-6">
                <div class="card stat-card shadow-sm p-3" style="border-left-color: #dc2626;">
                    <div class="small text-muted fw-bold text-uppercase" style="font-size:0.7rem;">Архівні клієнти</div>
                    <div class="fs-3 fw-bold text-danger">{{ stats.archived_clients }}</div>
                </div>
            </div>
            <div class="col-md-3 col-6">
                <div class="card stat-card shadow-sm p-3" style="border-left-color: #2563eb;">
                    <div class="small text-muted fw-bold text-uppercase" style="font-size:0.7rem;">Записів історії</div>
                    <div class="fs-3 fw-bold text-primary">{{ stats.negotiations }}</div>
                </div>
            </div>
            <div class="col-md-3 col-6">
                <div class="card stat-card shadow-sm p-3" style="border-left-color: #f59e0b;">
                    <div class="small text-muted fw-bold text-uppercase" style="font-size:0.7rem;">Інвойси / Дефіцит</div>
                    <div class="fs-3 fw-bold text-dark">{{ stats.invoices }} / {{ stats.lost_demand }}</div>
                </div>
            </div>
        </div>

        <div class="card border-0 shadow-sm mb-4">
            <div class="card-header bg-dark text-white fw-bold py-2.5">
                <i class="bi bi-cloud-download me-1 text-warning"></i> Швидке вивантаження повної бази
            </div>
            <div class="card-body p-3">
                <div class="row g-3">
                    <div class="col-md-6">
                        <div class="border rounded p-3 bg-light h-100 d-flex flex-column justify-content-between">
                            <div>
                                <h6 class="fw-bold text-dark mb-1">📥 Повна база клієнтів (Excel)</h6>
                                <p class="small text-muted mb-3">Усі {{ stats.total_clients }} клієнтів (активні + архів), контакти №1/№2, телефони, WhatsApp, email, бренди, ABC, оплати та повна історія перемовин.</p>
                            </div>
                            <a href="{{ export_clients_url }}?status_view=all" class="btn btn-success fw-bold w-100">
                                <i class="bi bi-file-earmark-excel me-1"></i> Скачати ПОВНУ базу клієнтів (.xlsx)
                            </a>
                        </div>
                    </div>
                    <div class="col-md-6">
                        <div class="border rounded p-3 bg-light h-100 d-flex flex-column justify-content-between">
                            <div>
                                <h6 class="fw-bold text-dark mb-1">💾 Повний бекап усієї CRM (Excel)</h6>
                                <p class="small text-muted mb-3">Багатоаркушевий архів усієї БД: Клієнти, Історія перемовин, Річний план, Інвойси, Позиції інвойсів та Упущений попит.</p>
                            </div>
                            <a href="{{ export_backup_url }}" class="btn btn-primary fw-bold w-100">
                                <i class="bi bi-database-down me-1"></i> Скачати повний бекап CRM (.xlsx)
                            </a>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <div class="card border-0 shadow-sm">
            <div class="card-header bg-white fw-bold py-2.5 border-bottom">
                <i class="bi bi-funnel me-1 text-primary"></i> Вивантаження бази клієнтів за фільтрами
            </div>
            <div class="card-body p-3">
                <form method="GET" action="{{ export_clients_url }}" class="row g-2.5 align-items-end">
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">Статус клієнтів</label>
                        <select name="status_view" class="form-select form-select-sm">
                            <option value="all" selected>📁 Усі (Активні + Архів)</option>
                            <option value="active">🟢 Тільки активні</option>
                            <option value="archived">⛔ Тільки архів</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">Країна</label>
                        <select name="countries" class="form-select form-select-sm">
                            <option value="">Усі країни</option>
                            {% for c in countries %}
                            <option value="{{ c|lower }}">{{ c }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">Тип покупця</label>
                        <select name="buyer_type" class="form-select form-select-sm">
                            <option value="">Усі типи</option>
                            <option value="інтернет-магазин">інтернет-магазин</option>
                            <option value="гуртовий клієнт">гуртовий клієнт</option>
                            <option value="фермерське господарство">фермерське господарство</option>
                            <option value="виробник">виробник</option>
                            <option value="надання послуг">надання послуг</option>
                            <option value="роздрібний покупець">роздрібний покупець</option>
                            <option value="Дилер сг техніки">Дилер сг техніки</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">Канал залучення</label>
                        <select name="acquisition_channel" class="form-select form-select-sm">
                            <option value="">Усі канали</option>
                            <option value="Реклама">📢 Реклама</option>
                            <option value="Органіка">🌱 Органіка</option>
                            <option value="Аутріч">🎯 Аутріч</option>
                            <option value="Наявна база">🔄 Наявна база</option>
                            <option value="none">⚪ Не вказано</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">Зацікавленість</label>
                        <select name="interest" class="form-select form-select-sm">
                            <option value="">Усі статуси</option>
                            <option value="зацікавленість">😍 Висока</option>
                            <option value="середня зацікавленість">🤔 Середня</option>
                            <option value="немає зацікавленості">😴 Немає</option>
                            <option value="не опрацьовано">❓ Не опрацьовано</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">Етап угоди</label>
                        <select name="deal_stage" class="form-select form-select-sm">
                            <option value="">Усі етапи</option>
                            <option value="request">📩 Запит на підбір</option>
                            <option value="kp_sent">📋 КП надіслано</option>
                            <option value="invoice_sent">📄 Рахунок надіслано</option>
                            <option value="paid">💰 Оплачено</option>
                            <option value="shipped">📦 Відвантажено</option>
                            <option value="refused">❌ Відмова</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small fw-bold mb-1">ABC (Авто)</label>
                        <select name="abc" class="form-select form-select-sm">
                            <option value="">Усі групи</option>
                            <option value="a">🅰️ Група A</option>
                            <option value="b">🅱️ Група B</option>
                            <option value="c">🅲 Група C</option>
                            <option value="none">⚪ Без оплат</option>
                        </select>
                    </div>
                    <div class="col-md-3">
                        <button type="submit" class="btn btn-sm btn-outline-success fw-bold w-100">
                            <i class="bi bi-download me-1"></i> Скачати за фільтром (.xlsx)
                        </button>
                    </div>
                </form>
            </div>
        </div>
    </div>
</body>
</html>"""


def _check_admin_rate_limit(ip_addr):
    now = time.time()
    window = 300
    attempts = [ts for ts in _ADMIN_LOGIN_ATTEMPTS.get(ip_addr, []) if now - ts < window]
    _ADMIN_LOGIN_ATTEMPTS[ip_addr] = attempts
    return len(attempts) < 5


def _record_admin_failed_attempt(ip_addr):
    now = time.time()
    attempts = [ts for ts in _ADMIN_LOGIN_ATTEMPTS.get(ip_addr, []) if now - ts < 300]
    attempts.append(now)
    _ADMIN_LOGIN_ATTEMPTS[ip_addr] = attempts


@app.route(f'/{ADMIN_PANEL_SLUG}', methods=['GET', 'POST'], endpoint='hidden_admin_panel')
def hidden_admin_panel():
    error = None
    client_ip = (request.headers.get('X-Forwarded-For') or request.remote_addr or 'unknown').split(',')[0].strip()

    if request.method == 'POST':
        if not _check_admin_rate_limit(client_ip):
            error = 'Забагато невдалих спроб входу. Повторіть через 5 хвилин.'
            return render_template_string(_ADMIN_LOGIN_HTML, error=error), 429

        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        if hmac.compare_digest(username, str(ADMIN_USERNAME)) and hmac.compare_digest(password, str(ADMIN_PASSWORD)):
            _ADMIN_LOGIN_ATTEMPTS.pop(client_ip, None)
            admin_token = secrets.token_urlsafe(24)
            session.permanent = False
            session['admin_logged_in'] = True
            session['admin_tab_token'] = admin_token
            session['admin_last_active'] = int(time.time())
            return render_template_string(
                '<!DOCTYPE html><html lang="uk"><head><meta charset="utf-8"><title>Вхід...</title>'
                '<script>try{sessionStorage.setItem("crm_admin_tab_token", {{ tok|tojson }});}catch(e){}'
                'window.location.replace({{ target|tojson }});</script></head><body></body></html>',
                tok=admin_token,
                target=url_for('hidden_admin_panel')
            )
        else:
            _record_admin_failed_attempt(client_ip)
            error = 'Невірний логін або пароль адміністратора'
            return render_template_string(_ADMIN_LOGIN_HTML, error=error), 401

    if not _is_valid_admin_session():
        session.pop('admin_logged_in', None)
        session.pop('admin_tab_token', None)
        session.pop('admin_last_active', None)
        return render_template_string(_ADMIN_LOGIN_HTML, error=error)

    session['admin_last_active'] = int(time.time())
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM clients WHERE is_active IS NOT FALSE")
    active_cnt = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM clients WHERE is_active IS FALSE")
    archived_cnt = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM negotiations")
    neg_cnt = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM client_invoices")
    inv_cnt = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM lost_demand")
    ld_cnt = cur.fetchone()[0]
    cur.execute("SELECT DISTINCT country FROM clients WHERE country IS NOT NULL AND country != '' ORDER BY country ASC")
    countries = [r[0] for r in cur.fetchall()]
    cur.close()
    conn.close()

    stats = {
        'active_clients': active_cnt,
        'archived_clients': archived_cnt,
        'total_clients': active_cnt + archived_cnt,
        'negotiations': neg_cnt,
        'invoices': inv_cnt,
        'lost_demand': ld_cnt
    }
    return render_template_string(
        _ADMIN_PANEL_HTML,
        stats=stats,
        countries=countries,
        admin_tab_token=session.get('admin_tab_token', ''),
        admin_logout_url=url_for('hidden_admin_logout'),
        export_clients_url=url_for('hidden_admin_export_clients'),
        export_backup_url=url_for('hidden_admin_export_backup')
    )


@app.route(f'/{ADMIN_PANEL_SLUG}/logout', methods=['GET', 'POST'], endpoint='hidden_admin_logout')
def hidden_admin_logout():
    session.pop('admin_logged_in', None)
    session.pop('admin_tab_token', None)
    session.pop('admin_last_active', None)
    return render_template_string(
        '<!DOCTYPE html><html lang="uk"><head><meta charset="utf-8"><title>Вихід...</title>'
        '<script>try{sessionStorage.removeItem("crm_admin_tab_token");}catch(e){}'
        'window.location.replace({{ target|tojson }});</script></head><body></body></html>',
        target=url_for('hidden_admin_panel')
    )


@app.route(f'/{ADMIN_PANEL_SLUG}/export_clients', endpoint='hidden_admin_export_clients')
@admin_required
def hidden_admin_export_clients():
    return export_excel()


@app.route(f'/{ADMIN_PANEL_SLUG}/export_full_backup', endpoint='hidden_admin_export_backup')
@admin_required
def hidden_admin_export_backup():
    conn = get_db_connection()
    tables_queries = [
        ('Клієнти', "SELECT * FROM clients ORDER BY id ASC", "0F172A"),
        ('Перемовини', (
            "SELECT n.id, n.client_id, c.name AS client_name, n.date, n.author, n.result "
            "FROM negotiations n LEFT JOIN clients c ON n.client_id = c.id "
            "ORDER BY n.id DESC"
        ), "1E3A5F"),
        ('Річний план', (
            "SELECT sp.id, sp.client_id, c.name AS client_name, c.country, "
            "COALESCE(sp.plan_year, 2026) AS plan_year, sp.month_name, "
            "sp.planned_amount, sp.actual_amount, sp.payment_date "
            "FROM sales_plans sp LEFT JOIN clients c ON sp.client_id = c.id "
            "ORDER BY COALESCE(sp.plan_year, 2026) DESC, sp.id DESC"
        ), "166534"),
        ('Інвойси', (
            "SELECT ci.id, ci.client_id, c.name AS client_name, ci.invoice_number, ci.invoice_date, "
            "ci.goods_amount, ci.shipping_amount, ci.total_amount, ci.vat_pct, ci.currency, "
            "ci.file_name, ci.note, ci.created_at "
            "FROM client_invoices ci LEFT JOIN clients c ON ci.client_id = c.id "
            "ORDER BY ci.invoice_date DESC, ci.id DESC"
        ), "0F766E"),
        ('Позиції інвойсів', (
            "SELECT cii.id, cii.invoice_id, ci.invoice_number, c.name AS client_name, "
            "cii.item_no, cii.article, cii.oem_article, cii.hs_code, cii.description, "
            "cii.quantity, cii.unit_price, cii.amount, cii.is_service, cii.part_group "
            "FROM client_invoice_items cii "
            "LEFT JOIN client_invoices ci ON cii.invoice_id = ci.id "
            "LEFT JOIN clients c ON cii.client_id = c.id "
            "ORDER BY cii.invoice_id DESC, cii.item_no ASC"
        ), "334155"),
        ('Упущений попит', (
            "SELECT ld.id, ld.created_at, c.name AS client_name, ld.article, ld.title, "
            "ld.quantity, ld.price, ld.in_mayer_catalog, ld.warehouse_ukraine, "
            "ld.price_source, ld.manufacturer_type, ld.part_group, "
            "ld.machine_model_part_type, ld.note "
            "FROM lost_demand ld LEFT JOIN clients c ON ld.client_id = c.id "
            "ORDER BY ld.id DESC"
        ), "991B1B")
    ]
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        for sheet_name, q, color_hex in tables_queries:
            df_t = pd.read_sql(q, conn)
            df_t.to_excel(writer, index=False, sheet_name=sheet_name)
            style_excel_worksheet(writer.sheets[sheet_name], header_fill_hex=color_hex)
    conn.close()
    output.seek(0)
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Mayer_CRM_FULL_BACKUP_{datetime.now().strftime("%Y-%m-%d_%H%M")}.xlsx'
    )


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
