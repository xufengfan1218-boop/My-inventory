"""
进销存管理系统 - SQLite数据库逻辑
包含：商品管理、采购入库、销售出库、库存管理
"""

import sqlite3
import os
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(__file__), "inventory.db")


def get_connection():
    """获取数据库连接"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    """初始化数据库，创建所有表"""
    conn = get_connection()
    cursor = conn.cursor()

    # ========== 商品表 ==========
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,                -- 商品名称
            spec TEXT DEFAULT '',              -- 规格型号
            unit TEXT DEFAULT '个',            -- 计量单位
            category TEXT DEFAULT '其他',      -- 商品分类
            min_stock REAL DEFAULT 0,          -- 最低库存预警
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    """)

    # ========== 采购入库表 ==========
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,       -- 商品ID
            quantity REAL NOT NULL,            -- 入库数量
            unit_price REAL NOT NULL,          -- 入库单价
            total_amount REAL NOT NULL,        -- 入库总金额 = quantity * unit_price
            supplier TEXT DEFAULT '',          -- 供应商
            purchase_date TEXT NOT NULL,       -- 入库日期
            operator TEXT DEFAULT '',          -- 操作员
            remark TEXT DEFAULT '',            -- 备注
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (product_id) REFERENCES products(id)
        )
    """)

    # ========== 销售出库表 ==========
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,       -- 商品ID
            quantity REAL NOT NULL,            -- 出库数量
            unit_price REAL NOT NULL,          -- 出库单价
            total_amount REAL NOT NULL,        -- 出库总金额 = quantity * unit_price
            customer TEXT DEFAULT '',          -- 客户
            sale_date TEXT NOT NULL,           -- 出库日期
            operator TEXT DEFAULT '',          -- 操作员
            remark TEXT DEFAULT '',            -- 备注
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (product_id) REFERENCES products(id)
        )
    """)

    # ========== 库存视图（实时计算） ==========
    cursor.execute("""
        CREATE VIEW IF NOT EXISTS inventory_view AS
        SELECT
            p.id AS product_id,
            p.name,
            p.spec,
            p.unit,
            p.category,
            p.min_stock,
            COALESCE(pur.total_purchased, 0) AS total_purchased,
            COALESCE(sal.total_sold, 0) AS total_sold,
            COALESCE(pur.total_purchased, 0) - COALESCE(sal.total_sold, 0) AS stock_quantity,
            CASE
                WHEN COALESCE(pur.total_purchased, 0) - COALESCE(sal.total_sold, 0) <= 0 THEN '无库存'
                WHEN p.min_stock > 0 AND COALESCE(pur.total_purchased, 0) - COALESCE(sal.total_sold, 0) <= p.min_stock THEN '库存不足'
                ELSE '库存正常'
            END AS stock_status
        FROM products p
        LEFT JOIN (
            SELECT product_id, SUM(quantity) AS total_purchased
            FROM purchases GROUP BY product_id
        ) pur ON p.id = pur.product_id
        LEFT JOIN (
            SELECT product_id, SUM(quantity) AS total_sold
            FROM sales GROUP BY product_id
        ) sal ON p.id = sal.product_id
    """)

    # ========== 索引（提高查询性能） ==========
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchases_product
        ON purchases(product_id)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchases_date
        ON purchases(purchase_date)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_sales_product
        ON sales(product_id)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_sales_date
        ON sales(sale_date)
    """)

    conn.commit()
    conn.close()
    print(f"[✓] 数据库初始化完成: {DB_PATH}")


# ==================== 商品管理 ====================

def add_product(name, spec="", unit="个", category="其他", min_stock=0):
    """添加商品"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO products (name, spec, unit, category, min_stock) VALUES (?, ?, ?, ?, ?)",
        (name, spec, unit, category, min_stock)
    )
    conn.commit()
    product_id = cursor.lastrowid
    conn.close()
    return product_id


def get_all_products():
    """获取所有商品"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM products ORDER BY id")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_product(product_id):
    """获取单个商品"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM products WHERE id = ?", (product_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def update_product(product_id, **kwargs):
    """更新商品信息"""
    allowed_fields = {"name", "spec", "unit", "category", "min_stock"}
    fields = {k: v for k, v in kwargs.items() if k in allowed_fields}
    if not fields:
        return False
    fields["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [product_id]
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"UPDATE products SET {set_clause} WHERE id = ?", values)
    conn.commit()
    conn.close()
    return True


def delete_product(product_id):
    """删除商品（同时删除相关采购和销售记录）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM purchases WHERE product_id = ?", (product_id,))
    cursor.execute("DELETE FROM sales WHERE product_id = ?", (product_id,))
    cursor.execute("DELETE FROM products WHERE id = ?", (product_id,))
    conn.commit()
    conn.close()
    return True


# ==================== 采购入库 ====================

def add_purchase(product_id, quantity, unit_price, purchase_date=None,
                 supplier="", operator="", remark=""):
    """添加采购入库记录，自动计算总金额"""
    if purchase_date is None:
        purchase_date = datetime.now().strftime("%Y-%m-%d")
    total_amount = round(quantity * unit_price, 2)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO purchases
           (product_id, quantity, unit_price, total_amount, supplier, purchase_date, operator, remark)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (product_id, quantity, unit_price, total_amount, supplier, purchase_date, operator, remark)
    )
    conn.commit()
    purchase_id = cursor.lastrowid
    conn.close()
    return purchase_id


def get_all_purchases():
    """获取所有采购记录（含商品名称）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT pu.*, p.name AS product_name, p.spec, p.unit
        FROM purchases pu
        JOIN products p ON pu.product_id = p.id
        ORDER BY pu.purchase_date DESC, pu.id DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_purchases_by_date(start_date, end_date):
    """按日期范围查询采购记录"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT pu.*, p.name AS product_name, p.spec, p.unit
        FROM purchases pu
        JOIN products p ON pu.product_id = p.id
        WHERE pu.purchase_date BETWEEN ? AND ?
        ORDER BY pu.purchase_date DESC, pu.id DESC
    """, (start_date, end_date))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_purchase_stats():
    """获取采购统计信息"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            COUNT(*) AS total_orders,
            SUM(quantity) AS total_quantity,
            SUM(total_amount) AS total_amount
        FROM purchases
    """)
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else {"total_orders": 0, "total_quantity": 0, "total_amount": 0}


# ==================== 销售出库 ====================

def add_sale(product_id, quantity, unit_price, sale_date=None,
             customer="", operator="", remark=""):
    """添加销售出库记录，自动计算总金额"""
    if sale_date is None:
        sale_date = datetime.now().strftime("%Y-%m-%d")
    total_amount = round(quantity * unit_price, 2)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO sales
           (product_id, quantity, unit_price, total_amount, customer, sale_date, operator, remark)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (product_id, quantity, unit_price, total_amount, customer, sale_date, operator, remark)
    )
    conn.commit()
    sale_id = cursor.lastrowid
    conn.close()
    return sale_id


def get_all_sales():
    """获取所有销售记录（含商品名称）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT sa.*, p.name AS product_name, p.spec, p.unit
        FROM sales sa
        JOIN products p ON sa.product_id = p.id
        ORDER BY sa.sale_date DESC, sa.id DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_sales_by_date(start_date, end_date):
    """按日期范围查询销售记录"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT sa.*, p.name AS product_name, p.spec, p.unit
        FROM sales sa
        JOIN products p ON sa.product_id = p.id
        WHERE sa.sale_date BETWEEN ? AND ?
        ORDER BY sa.sale_date DESC, sa.id DESC
    """, (start_date, end_date))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_sale_stats():
    """获取销售统计信息"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            COUNT(*) AS total_orders,
            SUM(quantity) AS total_quantity,
            SUM(total_amount) AS total_amount
        FROM sales
    """)
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else {"total_orders": 0, "total_quantity": 0, "total_amount": 0}


# ==================== 库存查询 ====================

def get_inventory():
    """获取实时库存（通过视图计算）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM inventory_view
        ORDER BY stock_quantity DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_low_stock_products():
    """获取库存不足的商品（预警）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM inventory_view
        WHERE stock_status IN ('无库存', '库存不足')
        ORDER BY stock_quantity ASC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_inventory_summary():
    """获取库存汇总信息"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            COUNT(*) AS total_products,
            SUM(stock_quantity) AS total_stock,
            SUM(CASE WHEN stock_status = '无库存' THEN 1 ELSE 0 END) AS zero_stock_count,
            SUM(CASE WHEN stock_status = '库存不足' THEN 1 ELSE 0 END) AS low_stock_count,
            SUM(CASE WHEN stock_status = '库存正常' THEN 1 ELSE 0 END) AS normal_stock_count
        FROM inventory_view
    """)
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else {
        "total_products": 0, "total_stock": 0,
        "zero_stock_count": 0, "low_stock_count": 0, "normal_stock_count": 0
    }


def search_inventory(keyword):
    """搜索库存（按商品名称或规格）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM inventory_view
        WHERE name LIKE ? OR spec LIKE ?
        ORDER BY stock_quantity DESC
    """, (f"%{keyword}%", f"%{keyword}%"))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


# ==================== 全联动：采购/销售自动更新库存 ====================

def get_inventory_for_product(product_id):
    """获取单个商品的实时库存"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM inventory_view WHERE product_id = ?
    """, (product_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def check_stock_sufficient(product_id, quantity):
    """检查库存是否足够（出库前调用）"""
    inv = get_inventory_for_product(product_id)
    if not inv:
        return False, 0
    return inv["stock_quantity"] >= quantity, inv["stock_quantity"]


# ==================== 工具函数：数据备份 ====================

def backup_database(backup_path=None):
    """备份数据库"""
    if backup_path is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(os.path.dirname(__file__), f"backup_{timestamp}.db")
    conn = get_connection()
    b_conn = sqlite3.connect(backup_path)
    conn.backup(b_conn)
    b_conn.close()
    conn.close()
    print(f"[✓] 数据库已备份至: {backup_path}")
    return backup_path


# ==================== 测试数据 ====================

def seed_demo_data():
    """插入演示数据"""
    # 添加商品
    p1 = add_product("华为MateBook X Pro", "i7/16GB/512GB", "台", "笔记本", 5)
    p2 = add_product("罗技MX Master 3", "无线蓝牙鼠标", "个", "鼠标", 10)
    p3 = add_product("三星27寸显示器", "27英寸/4K/IPS", "台", "显示器", 3)
    p4 = add_product("金士顿DTX 64G", "USB3.2 U盘", "个", "存储", 20)
    p5 = add_product("戴尔OptiPlex 7080", "i7/16GB/256GB", "台", "台式机", 2)

    # 采购入库
    add_purchase(p1, 20, 8500.00, "2026-05-01", "华为代理", "张三", "首批到货")
    add_purchase(p2, 50, 450.00, "2026-05-02", "罗技代理", "张三", "")
    add_purchase(p3, 15, 2200.00, "2026-05-03", "三星代理", "李四", "")
    add_purchase(p4, 100, 65.00, "2026-05-05", "金士顿代理", "张三", "促销备货")
    add_purchase(p5, 10, 4800.00, "2026-05-06", "戴尔代理", "李四", "")

    # 销售出库
    add_sale(p1, 8, 9500.00, "2026-05-10", "科技公司A", "王五", "企业订单")
    add_sale(p2, 20, 520.00, "2026-05-11", "电商平台B", "王五", "")
    add_sale(p3, 5, 2600.00, "2026-05-12", "设计公司C", "赵六", "")
    add_sale(p4, 30, 79.00, "2026-05-13", "电商平台B", "王五", "618备货")
    add_sale(p1, 3, 9500.00, "2026-05-15", "金融公司D", "赵六", "")

    print("[✓] 演示数据插入完成")
    return {"products": 5, "purchases": 5, "sales": 5}


# ==================== 主入口 ====================

if __name__ == "__main__":
    print("=" * 50)
    print("  进销存管理系统 - 数据库初始化")
    print("=" * 50)

    # 初始化数据库
    init_db()

    # 清空旧数据并插入演示数据
    import_demo = input("是否插入演示数据？(y/n): ").strip().lower()
    if import_demo == "y":
        conn = get_connection()
        conn.execute("DELETE FROM purchases")
        conn.execute("DELETE FROM sales")
        conn.execute("DELETE FROM products")
        conn.commit()
        conn.close()
        seed_demo_data()

    # 打印库存概览
    print("\n" + "=" * 50)
    print("  当前库存概览")
    print("=" * 50)
    inventory = get_inventory()
    print(f"{'商品名称':<20} {'规格':<20} {'采购':<8} {'销售':<8} {'库存':<8} {'状态':<10}")
    print("-" * 74)
    for item in inventory:
        print(f"{item['name']:<20} {item['spec']:<20} "
              f"{item['total_purchased']:<8.0f} {item['total_sold']:<8.0f} "
              f"{item['stock_quantity']:<8.0f} {item['stock_status']:<10}")

    summary = get_inventory_summary()
    print("-" * 74)
    print(f"总商品数: {summary['total_products']}  "
          f"总库存: {summary['total_stock']:.0f}  "
          f"正常: {summary['normal_stock_count']}  "
          f"不足: {summary['low_stock_count']}  "
          f"无库存: {summary['zero_stock_count']}")

    print("\n[✓] 数据库逻辑完整，可以开始构建界面了！")
