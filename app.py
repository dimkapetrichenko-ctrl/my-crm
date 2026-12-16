import os
import re
import json
import time
import hmac
import secrets
import base64
import psycopg2
from psycopg2.extras import DictCursor
from flask import Flask, render_template, render_template_string, request, redirect, url_for, session, send_file, jsonify, abort, g, has_request_context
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
    SESSION_TIMEOUT_MINUTES = max(5, int(os.environ.get('SESSION_TIMEOUT_MINUTES', '480')))
except Exception:
    SESSION_TIMEOUT_MINUTES = 480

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


COUNTRY_NORMALIZATION_MAP = {
    'польша': 'Польща', 'polska': 'Польща', 'poland': 'Польща',
    'украина': 'Україна', 'ukraine': 'Україна',
    'германия': 'Німеччина', 'deutschland': 'Німеччина', 'germany': 'Німеччина',
    'словакия': 'Словаччина', 'slovakia': 'Словаччина',
    'чехия': 'Чехія', 'czechia': 'Чехія', 'czech republic': 'Чехія',
    'литва': 'Литва', 'lithuania': 'Литва',
    'латвия': 'Латвія', 'latvia': 'Латвія',
    'эстония': 'Естонія', 'estonia': 'Естонія',
    'венгрия': 'Угорщина', 'hungary': 'Угорщина',
    'румыния': 'Румунія', 'romania': 'Румунія',
    'молдова': 'Молдова', 'moldova': 'Молдова',
}


def normalize_country(country_val):
    s = (country_val or '').strip()
    if not s:
        return ''
    return COUNTRY_NORMALIZATION_MAP.get(s.lower(), s)


def get_db_connection():
    conn = psycopg2.connect(DATABASE_URL, sslmode='require')
    if has_request_context():
        conns = getattr(g, '_db_connections', None)
        if conns is None:
            conns = []
            g._db_connections = conns
        conns.append(conn)
    return conn


@app.teardown_request
def _close_request_db_connections(exc):
    conns = getattr(g, '_db_connections', None)
    if not conns:
        return
    for conn in conns:
        try:
            if not conn.closed:
                if exc is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                conn.close()
        except Exception:
            pass
    g._db_connections = []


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
    if not session.get('logged_in'):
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
    try:
    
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
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()

if DATABASE_URL:
    init_db()

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET' and _is_valid_crm_session():
        return redirect(url_for('index'))

    error = None
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        if hmac.compare_digest(username, str(CRM_USERNAME)) and hmac.compare_digest(password, str(CRM_PASSWORD)):
            session.permanent = False
            session['logged_in'] = True
            session['last_active'] = int(time.time())
            session.pop('tab_token', None)
            return redirect(url_for('index'))
        else:
            error = 'Невірний логін або пароль'
    return render_template('login.html', error=error)

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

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
            'name': str(r['name']) if r['name'] else '',
            'country': str(r['country']) if r['country'] else '',
            'contact_person': str(r['contact_person']) if r['contact_person'] else '',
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
    default_country = normalize_country(request.form.get('default_country', ''))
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

                country = normalize_country(clean_val(row.get('Країна', '')) or default_country)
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
        return jsonify({'success': False, 'messa
