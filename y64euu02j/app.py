"""
进销存管理系统 — Flask 后端
功能模块：
  1. 用户鉴权 (session /login /logout)
  2. 模糊匹配 (difflib 归一化 SKU)
  3. 允许负库存 + 异常看板
  4. 对冲流水识别 (is_offset) + 前台开关
  5. Excel 导入清洗
  6. 全联动采购⇄销售⇄库存
"""

import os
import sqlite3
import difflib
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Flask, request, jsonify, session, redirect,
    url_for, render_template, send_from_directory
)
import pandas as pd

# ── 配置 ──────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "inventory.db")
SECRET_KEY = os.environ.get("SECRET_KEY", "change-me-in-production-2026")

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["SESSION_PERMANENT"] = True

# ── 数据库连接 ──────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

# ── 初始化表结构 ────────────────────────────────
def init_db():
    conn = get_db()
    c = conn.cursor()
    # 商品表
    c.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            spec        TEXT DEFAULT '',
            unit        TEXT DEFAULT '个',
            category    TEXT DEFAULT '其他',
            min_stock   REAL DEFAULT 0,
            created_at  TEXT DEFAULT (datetime('now','localtime')),
            updated_at  TEXT DEFAULT (datetime('now','localtime'))
        )
    """)
    # 流水表（入库 + 出库 统一为 transactions）
    c.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id  INTEGER NOT NULL,
            type        TEXT NOT NULL CHECK(type IN ('in','out')),
            qty         REAL NOT NULL,
            price       REAL NOT NULL DEFAULT 0,
            total       REAL NOT NULL DEFAULT 0,
            counterpart TEXT DEFAULT '',          -- 对手方（供应商/客户）
            operator    TEXT DEFAULT '',
            note        TEXT DEFAULT '',
            tx_date     TEXT NOT NULL,
            created_at  TEXT DEFAULT (datetime('now','localtime')),
            is_offset   INTEGER DEFAULT 0,       -- 是否被识别为对冲流水
            offset_pair_id INTEGER DEFAULT NULL,  -- 对冲配对的流水 ID
            FOREIGN KEY (product_id) REFERENCES products(id)
        )
    """)
    # 索引
    c.execute("CREATE INDEX IF NOT EXISTS idx_tx_product ON transactions(product_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(tx_date)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_tx_offset ON transactions(is_offset)")

    # 库存视图：允许负库存，去掉原来的 CASE 限制
    c.execute("""
        CREATE VIEW IF NOT EXISTS inventory_view AS
        SELECT
            p.id AS product_id,
            p.name,
            p.spec,
            p.unit,
            p.category,
            p.min_stock,
            COALESCE(ins.total_in, 0)  AS total_in,
            COALESCE(outs.total_out,0) AS total_out,
            COALESCE(ins.total_in,0) - COALESCE(outs.total_out,0) AS stock_qty
        FROM products p
        LEFT JOIN (SELECT product_id, SUM(qty) total_in  FROM transactions WHERE type='in'  GROUP BY product_id) ins  ON p.id=ins.product_id
        LEFT JOIN (SELECT product_id, SUM(qty) total_out FROM transactions WHERE type='out' GROUP BY product_id) outs ON p.id=outs.product_id
    """)
    conn.commit()
    conn.close()

init_db()

# ── 鉴权装饰器 ─────────────────────────────────
def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if "user" not in session:
            return redirect(url_for("login_page"))
        return f(*a, **kw)
    return wrapper

def api_login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if "user" not in session:
            return jsonify({"ok": False, "error": "未登录"}), 401
        return f(*a, **kw)
    return wrapper

# ── 模糊匹配 ────────────────────────────────────
def fuzzy_match(raw_name, cutoff=0.6):
    """
    利用 difflib 将录入的商品名与历史 SKU 做模糊匹配，
    返回 (标准名称, 是否命中历史)。
    """
    conn = get_db()
    names = [r["name"] for r in conn.execute("SELECT DISTINCT name FROM products").fetchall()]
    conn.close()
    if not names:
        return raw_name.strip(), False
    # 先精确匹配
    exact = [n for n in names if n == raw_name.strip()]
    if exact:
        return exact[0], True
    matches = difflib.get_close_matches(raw_name.strip(), names, n=1, cutoff=cutoff)
    if matches:
        return matches[0], True
    return raw_name.strip(), False

# ── 对冲流水识别 ──────────────────────────────
def detect_offsets():
    """
    扫描所有未标记的交易，识别"一收一退"逻辑：
      同商品、同金额、1天内、方向相反 → 标记为 is_offset
    """
    conn = get_db()
    c = conn.cursor()
    rows = c.execute("""
        SELECT id, product_id, type, qty, price, total, tx_date
        FROM transactions WHERE is_offset=0
        ORDER BY product_id, tx_date
    """).fetchall()

    offset_ids = set()
    # 按商品分组
    groups = {}
    for r in rows:
        groups.setdefault(r["product_id"], []).append(r)

    for pid, txs in groups.items():
        for i, a in enumerate(txs):
            if a["id"] in offset_ids:
                continue
            for b in txs[i+1:]:
                if b["id"] in offset_ids:
                    continue
                if a["type"] == b["type"]:
                    continue  # 必须方向相反
                if abs(a["total"]) != abs(b["total"]):
                    continue  # 金额必须相等
                # 时间差 ≤ 1 天
                da = datetime.strptime(a["tx_date"], "%Y-%m-%d")
                db_ = datetime.strptime(b["tx_date"], "%Y-%m-%d")
                if abs((da - db_).days) > 1:
                    continue
                # 数量绝对值相等
                if abs(a["qty"]) != abs(b["qty"]):
                    continue
                # 配对成功
                offset_ids.add(a["id"])
                offset_ids.add(b["id"])
                c.execute("UPDATE transactions SET is_offset=1, offset_pair_id=? WHERE id=?", (b["id"], a["id"]))
                c.execute("UPDATE transactions SET is_offset=1, offset_pair_id=? WHERE id=?", (a["id"], b["id"]))
                break
    conn.commit()
    conn.close()
    return len(offset_ids) // 2

# ══════════════════════════════════════════════════
#  路由：页面
# ══════════════════════════════════════════════════

@app.route("/")
@login_required
def index():
    return render_template("index.html", user=session.get("user"))

@app.route("/login")
def login_page():
    if "user" in session:
        return redirect(url_for("index"))
    return render_template("login.html")

@app.route("/api/login", methods=["POST"])
def do_login():
    data = request.get_json()
    if not data:
        return jsonify({"ok": False, "error": "请提供用户名和密码"}), 400
    # ⚠️ 生产环境请使用密码哈希；此处为演示
    if data.get("password") != "admin123":
        return jsonify({"ok": False, "error": "密码错误"}), 401
    session["user"] = data.get("username", "管理员")
    session.permanent = True
    return jsonify({"ok": True, "user": session["user"]})

@app.route("/api/logout", methods=["POST"])
def do_logout():
    session.clear()
    return jsonify({"ok": True})

# ══════════════════════════════════════════════════
#  路由：商品与模糊匹配
# ══════════════════════════════════════════════════

@app.route("/api/products", methods=["GET"])
@api_login_required
def api_products():
    conn = get_db()
    rows = conn.execute("SELECT * FROM products ORDER BY id").fetchall()
    conn.close()
    return jsonify({"ok": True, "data": [dict(r) for r in rows]})

@app.route("/api/products", methods=["POST"])
@api_login_required
def api_add_product():
    body = request.get_json()
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "商品名称必填"}), 400
    conn = get_db()
    c = conn.cursor()
    c.execute(
        "INSERT INTO products (name,spec,unit,category,min_stock) VALUES (?,?,?,?,?)",
        (name, body.get("spec",""), body.get("unit","个"),
         body.get("category","其他"), float(body.get("minStock",0)))
    )
    conn.commit()
    pid = c.lastrowid
    conn.close()
    return jsonify({"ok": True, "data": {"id": pid}})

@app.route("/api/products/<int:pid>", methods=["DELETE"])
@api_login_required
def api_delete_product(pid):
    conn = get_db()
    conn.execute("DELETE FROM transactions WHERE product_id=?", (pid,))
    conn.execute("DELETE FROM products WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/fuzzy-match", methods=["POST"])
@api_login_required
def api_fuzzy_match():
    """前端录入时调用：传入 raw_name，返回建议的标准名称"""
    raw = (request.get_json() or {}).get("name", "")
    std, matched = fuzzy_match(raw)
    return jsonify({"ok": True, "standard": std, "matched": matched})

# ══════════════════════════════════════════════════
#  路由：交易（入库 / 出库）
# ══════════════════════════════════════════════════

@app.route("/api/transactions", methods=["GET"])
@api_login_required
def api_transactions():
    """获取流水。query: ?type=in|out&hide_offset=1"""
    tx_type = request.args.get("type")      # in/out
    hide_offset = request.args.get("hide_offset", "1")
    conn = get_db()
    sql = """
        SELECT t.*, p.name AS product_name, p.spec, p.unit
        FROM transactions t
        JOIN products p ON t.product_id = p.id
        WHERE 1=1
    """
    params = []
    if tx_type:
        sql += " AND t.type=?"
        params.append(tx_type)
    if hide_offset == "1":
        sql += " AND (t.is_offset IS NULL OR t.is_offset=0)"
    sql += " ORDER BY t.tx_date DESC, t.id DESC"
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return jsonify({"ok": True, "data": [dict(r) for r in rows]})

@app.route("/api/transactions", methods=["POST"])
@api_login_required
def api_add_transaction():
    """
    新增一笔交易（入库/出库）。
    支持负库存：出库时即使库存不足也允许（前端弹出预警）。
    """
    body = request.get_json()
    tx_type = body.get("type")
    if tx_type not in ("in", "out"):
        return jsonify({"ok": False, "error": "type 必须为 in 或 out"}), 400

    raw_name = (body.get("name") or "").strip()
    if not raw_name:
        return jsonify({"ok": False, "error": "商品名称必填"}), 400

    qty = float(body.get("qty", 1))
    price = float(body.get("price", 0))
    total = round(qty * price, 2)
    counterpart = (body.get("counterpart") or "").strip()
    note = (body.get("note") or "").strip()
    tx_date = body.get("txDate") or datetime.now().strftime("%Y-%m-%d")
    operator = body.get("operator") or session.get("user", "")

    conn = get_db()
    c = conn.cursor()

    # ── 模糊匹配：尝试归一化商品名 ──
    std_name, matched = fuzzy_match(raw_name)
    product = c.execute(
        "SELECT * FROM products WHERE name=?", (std_name,)
    ).fetchone()

    if not product:
        # 未命中历史 → 自动创建商品
        spec = (body.get("spec") or "").strip()
        unit = (body.get("unit") or "个").strip()
        category = (body.get("category") or "其他").strip()
        c.execute(
            "INSERT INTO products (name,spec,unit,category) VALUES (?,?,?,?)",
            (std_name, spec, unit, category)
        )
        pid = c.lastrowid
    else:
        pid = product["id"]

    # ── 出库时允许负库存，仅预警 ──
    warnings = []
    if tx_type == "out":
        cur = c.execute("""
            SELECT COALESCE(SUM(CASE WHEN type='in' THEN qty ELSE 0 END),0)
                 - COALESCE(SUM(CASE WHEN type='out' THEN qty ELSE 0 END),0) AS stock
            FROM transactions WHERE product_id=?
        """, (pid,)).fetchone()
        stock_qty = cur["stock"] if cur else 0
        if stock_qty <= 0:
            warnings.append(f"商品「{std_name}」当前库存 {stock_qty}，出库后将产生负库存")
        elif qty > stock_qty:
            warnings.append(f"商品「{std_name}」当前库存 {stock_qty}，出库 {qty} 后将产生负库存")

    c.execute("""
        INSERT INTO transactions
            (product_id, type, qty, price, total, counterpart, operator, note, tx_date)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (pid, tx_type, qty, price, total, counterpart, operator, note, tx_date))
    conn.commit()
    tx_id = c.lastrowid

    # 插入后自动运行对冲检测
    pairs = detect_offsets()

    conn.close()
    return jsonify({
        "ok": True,
        "data": {"id": tx_id, "product_id": pid, "product_name": std_name, "fuzzy_matched": matched},
        "warnings": warnings,
        "offset_pairs_detected": pairs
    })

@app.route("/api/transactions/<int:txid>", methods=["DELETE"])
@api_login_required
def api_delete_transaction(txid):
    conn = get_db()
    conn.execute("DELETE FROM transactions WHERE id=?", (txid,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/transactions/batch", methods=["POST"])
@api_login_required
def api_batch_import():
    """批量导入交易（来自 Excel 清洗后）"""
    body = request.get_json()
    items = body.get("items", [])
    tx_type = body.get("type", "in")
    count = 0
    errors = []
    conn = get_db()
    c = conn.cursor()
    for item in items:
        name = (item.get("name") or "").strip()
        if not name:
            continue
        spec = (item.get("spec") or "").strip()
        unit = (item.get("unit") or "个").strip()
        category = (item.get("category") or "其他").strip()
        qty = float(item.get("qty", 1))
        price = float(item.get("price", 0))
        total = round(qty * price, 2)
        counterpart = (item.get("counterpart") or "").strip()
        tx_date = item.get("txDate") or datetime.now().strftime("%Y-%m-%d")
        operator = item.get("operator") or session.get("user", "")
        note = item.get("note", "")

        std_name, _ = fuzzy_match(name)
        prod = c.execute("SELECT id FROM products WHERE name=?", (std_name,)).fetchone()
        if not prod:
            c.execute("INSERT INTO products (name,spec,unit,category) VALUES (?,?,?,?)",
                      (std_name, spec, unit, category))
            pid = c.lastrowid
        else:
            pid = prod["id"]

        c.execute("""
            INSERT INTO transactions
                (product_id, type, qty, price, total, counterpart, operator, note, tx_date)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (pid, tx_type, qty, price, total, counterpart, operator, note, tx_date))
        count += 1
    conn.commit()
    pairs = detect_offsets()
    conn.close()
    return jsonify({"ok": True, "imported": count, "offset_pairs": pairs, "errors": errors})

# ══════════════════════════════════════════════════
#  路由：库存
# ══════════════════════════════════════════════════

@app.route("/api/inventory", methods=["GET"])
@api_login_required
def api_inventory():
    hide_offset = request.args.get("hide_offset", "1")
    conn = get_db()
    sql = """
        SELECT iv.*,
               COALESCE((
                   SELECT SUM(CASE WHEN type='in' THEN qty ELSE 0 END)
                   FROM transactions t WHERE t.product_id=iv.product_id
               ),0) AS raw_in,
               COALESCE((
                   SELECT SUM(CASE WHEN type='out' THEN qty ELSE 0 END)
                   FROM transactions t WHERE t.product_id=iv.product_id
               ),0) AS raw_out
        FROM inventory_view iv
        ORDER BY iv.stock_qty ASC
    """
    rows = conn.execute(sql).fetchall()
    conn.close()
    return jsonify({"ok": True, "data": [dict(r) for r in rows]})

@app.route("/api/inventory/anomalies", methods=["GET"])
@api_login_required
def api_inventory_anomalies():
    """异常看板：所有库存 < 0 的商品"""
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM inventory_view WHERE stock_qty < 0
        ORDER BY stock_qty ASC
    """).fetchall()
    conn.close()
    return jsonify({"ok": True, "data": [dict(r) for r in rows]})

# ══════════════════════════════════════════════════
#  路由：对冲控制
# ══════════════════════════════════════════════════

@app.route("/api/detect-offsets", methods=["POST"])
@api_login_required
def api_run_detect():
    pairs = detect_offsets()
    return jsonify({"ok": True, "pairs": pairs})

@app.route("/api/offsets", methods=["GET"])
@api_login_required
def api_offsets():
    """列出所有被标记的对冲流水"""
    conn = get_db()
    rows = conn.execute("""
        SELECT t.*, p.name AS product_name
        FROM transactions t
        JOIN products p ON t.product_id=p.id
        WHERE t.is_offset=1
        ORDER BY t.tx_date DESC
    """).fetchall()
    conn.close()
    return jsonify({"ok": True, "data": [dict(r) for r in rows]})

# ══════════════════════════════════════════════════
#  路由：统计
# ══════════════════════════════════════════════════

@app.route("/api/stats", methods=["GET"])
@api_login_required
def api_stats():
    hide_offset = request.args.get("hide_offset", "1")
    offset_where = "AND (is_offset IS NULL OR is_offset=0)" if hide_offset == "1" else ""
    conn = get_db()
    r = conn.execute(f"""
        SELECT
            COUNT(DISTINCT product_id) AS total_products,
            COUNT(*) AS total_tx,
            SUM(CASE WHEN type='in' THEN 1 ELSE 0 END) AS in_count,
            SUM(CASE WHEN type='out' THEN 1 ELSE 0 END) AS out_count,
            COALESCE(SUM(CASE WHEN type='in' THEN total ELSE 0 END),0) AS in_amount,
            COALESCE(SUM(CASE WHEN type='out' THEN total ELSE 0 END),0) AS out_amount
        FROM transactions WHERE 1=1 {offset_where}
    """).fetchone()
    # 异常数
    anomaly = conn.execute("SELECT COUNT(*) AS cnt FROM inventory_view WHERE stock_qty<0").fetchone()
    conn.close()
    return jsonify({
        "ok": True,
        "data": dict(r) if r else {},
        "anomaly_count": anomaly["cnt"] if anomaly else 0
    })

# ══════════════════════════════════════════════════
#  路由：Excel 导入清洗
# ══════════════════════════════════════════════════

@app.route("/api/upload-excel", methods=["POST"])
@api_login_required
def api_upload_excel():
    """
    上传 Excel 文件，自动清洗列名，返回标准化 JSON 供前端预览。
    """
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "请上传文件"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"ok": False, "error": "文件名为空"}), 400

    try:
        df = pd.read_excel(f.stream)
    except Exception as e:
        return jsonify({"ok": False, "error": f"文件读取失败: {e}"}), 400

    if df.empty:
        return jsonify({"ok": False, "error": "表格为空"}), 400

    # ── 列名自动映射 ──
    col_map = {
        "name": ["名称","品名","商品","产品","货品","物料","物品","name","Name"],
        "spec": ["规格","型号","尺寸","spec","Spec"],
        "unit": ["单位","单元","unit","Unit"],
        "qty": ["数量","qty","Qty","入库量","出库量","进货量","销售数"],
        "price": ["单价","价格","price","Price","进货价","售价"],
        "total": ["金额","总价","总金额","总额","合计","total","Total"],
        "counterpart": ["供应商","供货商","厂家","客户","顾客","买家","supplier","customer"],
        "date": ["日期","时间","date","Date","入库日期","出库日期"],
    }
    col_match = {}
    for std, aliases in col_map.items():
        for col in df.columns:
            if any(a in str(col) for a in aliases):
                col_match[std] = col
                break

    if "name" not in col_match:
        # 降级：取第一列作为商品名
        col_match["name"] = df.columns[0]

    # ── 清洗 ──
    rows = []
    name_col = col_match["name"]
    for _, row in df.iterrows():
        raw_name = str(row.get(name_col, "")).strip()
        if not raw_name or raw_name == "nan":
            continue
        qty_col = col_match.get("qty")
        prc_col = col_match.get("price")
        raw_qty = row.get(qty_col) if qty_col else None
        raw_prc = row.get(prc_col) if prc_col else None
        try:
            qty = float(raw_qty) if raw_qty is not None and raw_qty != "" else 1
        except:
            qty = 1
        try:
            price = float(raw_prc) if raw_prc is not None and raw_prc != "" else 0
        except:
            price = 0

        spec = str(row.get(col_match.get("spec",""), "")).strip() if col_match.get("spec") else ""
        if spec == "nan": spec = ""
        unit = str(row.get(col_match.get("unit",""), "")).strip() if col_match.get("unit") else ""
        if unit == "nan": unit = ""
        cp = str(row.get(col_match.get("counterpart",""), "")).strip() if col_match.get("counterpart") else ""
        if cp == "nan": cp = ""
        dt = str(row.get(col_match.get("date",""), "")).strip() if col_match.get("date") else ""
        if dt == "nan" or not dt: dt = datetime.now().strftime("%Y-%m-%d")

        # 模糊匹配标准化名称
        std_name, matched = fuzzy_match(raw_name)
        rows.append({
            "name": std_name,
            "fuzzy_matched": matched,
            "raw_name": raw_name,
            "spec": spec,
            "unit": unit or "个",
            "qty": qty,
            "price": price,
            "counterpart": cp,
            "txDate": dt,
        })

    # 去重合并同类项
    from collections import defaultdict
    groups = defaultdict(lambda: {"qty": 0, "price": 0, "total": 0, "counterpart": "", "spec": "", "unit": "个", "txDate": ""})
    for r in rows:
        key = r["name"]
        groups[key]["qty"] += r["qty"]
        groups[key]["price"] = r["price"]
        groups[key]["spec"] = r["spec"] or groups[key]["spec"]
        groups[key]["unit"] = r["unit"] or "个"
        groups[key]["counterpart"] = r["counterpart"] or groups[key]["counterpart"]
        groups[key]["txDate"] = r["txDate"] or groups[key]["txDate"]

    merged = []
    for name, g in groups.items():
        merged.append({
            "name": name,
            "spec": g["spec"],
            "unit": g["unit"],
            "qty": g["qty"],
            "price": g["price"],
            "total": round(g["qty"] * g["price"], 2),
            "counterpart": g["counterpart"],
            "txDate": g["txDate"],
        })

    return jsonify({
        "ok": True,
        "rows": merged,
        "total_raw": len(rows),
        "total_merged": len(merged)
    })

# ══════════════════════════════════════════════════
#  静态文件 & 启动
# ══════════════════════════════════════════════════

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_ENV") == "development"
    app.run(host="0.0.0.0", port=port, debug=debug)