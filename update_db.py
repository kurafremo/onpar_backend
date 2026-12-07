import psycopg2
from psycopg2 import sql
import os
from dotenv import load_dotenv
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def update_database():
    # .env dosyasını zorla oku
    load_dotenv()
    
    # URL'yi doğrudan ortam değişkenlerinden çek
    db_url_raw = os.getenv("SQLALCHEMY_DATABASE_URL")
    
    if not db_url_raw:
        logger.error("HATA: .env dosyasında SQLALCHEMY_DATABASE_URL bulunamadı!")
        return

    try:
        # psycopg2'nin anlayacağı formata (saf postgresql://) çeviriyoruz
        db_url = db_url_raw.replace("postgresql+psycopg://", "postgresql://")
        
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        cursor = conn.cursor()

        # Eksik sütunları ekle
        logger.info("Veritabanı güncelleniyor: 'is_opportunity', 'category', 'compatible_vehicles' sütunları ekleniyor...")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS is_opportunity BOOLEAN DEFAULT FALSE;")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS category VARCHAR(100);")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS compatible_vehicles TEXT;")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS needs_manual_review BOOLEAN DEFAULT FALSE;")
        cursor.execute("ALTER TABLE spare_parts ADD COLUMN IF NOT EXISTS proposed_buy_price DOUBLE PRECISION;")
        cursor.execute("UPDATE spare_parts SET compatible_vehicles = model WHERE compatible_vehicles IS NULL AND model IS NOT NULL;")

        # Kurumsal Tedarikçi Yönetimi & Cari Bakiye & B2B Web Sitesi Sütunları
        logger.info("Tedarikçi Yönetimi, B2B Web Sitesi ve Cari Hareketler güncelleniyor...")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS contact_info VARCHAR(255);")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS b2b_website VARCHAR(255);")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS balance DOUBLE PRECISION DEFAULT 0.0;")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS iban VARCHAR(50);")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS bank_name VARCHAR(100);")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN DEFAULT FALSE;")
        cursor.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITH TIME ZONE;")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suppliers_is_deleted ON suppliers(is_deleted);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suppliers_name ON suppliers(name);")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS supplier_transactions (
            id SERIAL PRIMARY KEY,
            supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
            transaction_type VARCHAR(50) NOT NULL,
            amount DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            payment_method VARCHAR(50) DEFAULT 'Nakit',
            document_no VARCHAR(100),
            description TEXT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_supplier_trans_sup_id ON supplier_transactions(supplier_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_supplier_trans_created ON supplier_transactions(created_at);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_supplier_trans_type ON supplier_transactions(transaction_type);")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_spare_parts_supplier_id ON spare_parts(supplier_id);")
        
        # Foreign key güvenliği
        cursor.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.table_constraints 
                    WHERE constraint_name = 'fk_spare_parts_supplier'
                ) THEN
                    ALTER TABLE spare_parts 
                    ADD CONSTRAINT fk_spare_parts_supplier 
                    FOREIGN KEY (supplier_id) REFERENCES suppliers(id) ON DELETE SET NULL;
                END IF;
            END $$;
        """)

        # --- TOROS (TAMİRHANE ERP) TABLOLARI ---
        logger.info("Toros Tamirhane modülü tabloları (vehicles, work_orders, work_order_items) oluşturuluyor...")
        
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS vehicles (
            id SERIAL PRIMARY KEY,
            plate_number VARCHAR(20) NOT NULL UNIQUE,
            brand VARCHAR(100) NOT NULL,
            model VARCHAR(100) NOT NULL,
            model_year INTEGER,
            vin_number VARCHAR(50),
            engine_code VARCHAR(50),
            mileage INTEGER DEFAULT 0 NOT NULL,
            customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
            notes TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_vehicles_plate ON vehicles(plate_number);
        CREATE INDEX IF NOT EXISTS idx_vehicles_customer ON vehicles(customer_id);
        CREATE INDEX IF NOT EXISTS idx_vehicles_brand ON vehicles(brand);
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_orders (
            id SERIAL PRIMARY KEY,
            order_number VARCHAR(50) NOT NULL UNIQUE,
            vehicle_id INTEGER REFERENCES vehicles(id) ON DELETE RESTRICT,
            vehicle_plate VARCHAR(20),
            customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
            assigned_mechanic_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'CREATED',
            complaints TEXT,
            complaint TEXT,
            diagnosis TEXT,
            mileage_in INTEGER,
            total_parts_amount NUMERIC(10, 2) DEFAULT 0.00 NOT NULL,
            total_labor_amount NUMERIC(10, 2) DEFAULT 0.00 NOT NULL,
            discount_amount NUMERIC(10, 2) DEFAULT 0.00 NOT NULL,
            total_cost NUMERIC(10, 2) DEFAULT 0.00 NOT NULL,
            grand_total NUMERIC(10, 2) DEFAULT 0.00 NOT NULL,
            invoice_pdf_path VARCHAR(255),
            closed_at TIMESTAMP WITH TIME ZONE,
            closed_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS vehicle_plate VARCHAR(20);
        ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS complaints TEXT;
        ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS total_cost NUMERIC(10, 2) DEFAULT 0.00 NOT NULL;
        ALTER TABLE work_orders ALTER COLUMN vehicle_id DROP NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_work_orders_status ON work_orders(status);
        CREATE INDEX IF NOT EXISTS idx_work_orders_vehicle ON work_orders(vehicle_id);
        CREATE INDEX IF NOT EXISTS idx_work_orders_plate ON work_orders(vehicle_plate);
        CREATE INDEX IF NOT EXISTS idx_work_orders_customer ON work_orders(customer_id);
        CREATE INDEX IF NOT EXISTS idx_work_orders_mechanic ON work_orders(assigned_mechanic_id);
        CREATE INDEX IF NOT EXISTS idx_work_orders_created ON work_orders(created_at);
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS work_order_items (
            id SERIAL PRIMARY KEY,
            work_order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
            item_type VARCHAR(20) NOT NULL,
            spare_part_id INTEGER REFERENCES spare_parts(id) ON DELETE SET NULL,
            product_id INTEGER REFERENCES spare_parts(id) ON DELETE SET NULL,
            description VARCHAR(255) NOT NULL,
            quantity NUMERIC(10, 2) NOT NULL DEFAULT 1.00,
            unit_price NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            total_price NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            stock_deducted BOOLEAN DEFAULT FALSE NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE work_order_items ADD COLUMN IF NOT EXISTS spare_part_id INTEGER REFERENCES spare_parts(id) ON DELETE SET NULL;
        UPDATE work_order_items SET spare_part_id = product_id WHERE spare_part_id IS NULL AND product_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_wo_items_order_id ON work_order_items(work_order_id);
        CREATE INDEX IF NOT EXISTS idx_wo_items_spare_part_id ON work_order_items(spare_part_id);
        CREATE INDEX IF NOT EXISTS idx_wo_items_product_id ON work_order_items(product_id);
        CREATE INDEX IF NOT EXISTS idx_wo_items_type ON work_order_items(item_type);
        """)

        # --- ÇİFT KASA (TOROS_KASA) VE INTERCOMPANY_TRANSACTIONS TABLOLARI ---
        logger.info("Çift Kasa (toros_kasa) ve Şirketler Arası Virman (intercompany_transactions) tabloları oluşturuluyor...")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS toros_kasa (
            id SERIAL PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE DEFAULT 'TOROS_KASA',
            balance NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            currency VARCHAR(10) NOT NULL DEFAULT 'TRY',
            description TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_toros_kasa_name ON toros_kasa(name);
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS intercompany_transactions (
            id SERIAL PRIMARY KEY,
            source_company VARCHAR(50) NOT NULL DEFAULT 'TOROS',
            target_company VARCHAR(50) NOT NULL DEFAULT 'ONPAR',
            transaction_type VARCHAR(60) NOT NULL DEFAULT 'CROSS_COMPANY_COLLECTION_VIRMAN',
            customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
            work_order_id INTEGER REFERENCES work_orders(id) ON DELETE SET NULL,
            amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            payment_method VARCHAR(50) NOT NULL DEFAULT 'Nakit',
            status VARCHAR(40) NOT NULL DEFAULT 'PENDING_SETTLEMENT',
            description TEXT,
            created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            settled_at TIMESTAMP WITH TIME ZONE,
            settled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ic_tx_source ON intercompany_transactions(source_company);
        CREATE INDEX IF NOT EXISTS idx_ic_tx_target ON intercompany_transactions(target_company);
        CREATE INDEX IF NOT EXISTS idx_ic_tx_customer ON intercompany_transactions(customer_id);
        CREATE INDEX IF NOT EXISTS idx_ic_tx_work_order ON intercompany_transactions(work_order_id);
        CREATE INDEX IF NOT EXISTS idx_ic_tx_status ON intercompany_transactions(status);
        CREATE INDEX IF NOT EXISTS idx_ic_tx_created ON intercompany_transactions(created_at);
        """)

        # --- FAZ 3 GÖREV 3: MÜŞTERİ (CARİ) BAKİYELERİNİN AYRIŞTIRILMASI ---
        logger.info("Faz 3 Görev 3: customers tablosuna toros_balance ve onpar_balance ekleniyor, eski balance verisi aktarılıyor...")
        cursor.execute("ALTER TABLE customers ADD COLUMN IF NOT EXISTS toros_balance NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
        cursor.execute("ALTER TABLE customers ADD COLUMN IF NOT EXISTS onpar_balance NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
        cursor.execute("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'customers' AND column_name = 'balance'
                ) THEN
                    UPDATE customers
                    SET onpar_balance = ROUND(COALESCE(balance, 0)::numeric, 2)
                    WHERE onpar_balance = 0 AND balance IS NOT NULL;

                    ALTER TABLE customers DROP COLUMN balance;
                END IF;
            END $$;
        """)

        # --- FAZ 3 GÖREV 1: FİNANSAL KOLONLARI FLOAT -> NUMERIC(10, 2) DÖNÜŞÜMÜ ---
        logger.info("Faz 3: Finansal sütunlar NUMERIC(10, 2) tipine dönüştürülüyor...")
        financial_migrations = [
            ("suppliers", "balance"),
            ("spare_parts", "buy_price"),
            ("spare_parts", "sell_price"),
            ("spare_parts", "proposed_buy_price"),
            ("sale_records", "unit_price"),
            ("sale_records", "total_price"),
            ("customers", "toros_balance"),
            ("customers", "onpar_balance"),
            ("customer_transactions", "amount"),
            ("supplier_transactions", "amount"),
            ("pending_price_approvals", "current_price"),
            ("pending_price_approvals", "market_price"),
            ("pending_price_approvals", "change_percentage"),
            ("opportunity_products", "market_price"),
            ("opportunity_products", "reference_price"),
            ("opportunity_products", "discount_percentage"),
            ("work_orders", "total_parts_amount"),
            ("work_orders", "total_labor_amount"),
            ("work_orders", "discount_amount"),
            ("work_orders", "total_cost"),
            ("work_orders", "grand_total"),
            ("work_order_items", "quantity"),
            ("work_order_items", "unit_price"),
            ("work_order_items", "total_price"),
            ("toros_kasa", "balance"),
            ("intercompany_transactions", "amount"),
        ]
        for tbl_name, col_name in financial_migrations:
            cursor.execute(
                sql.SQL(
                    "ALTER TABLE {tbl} ALTER COLUMN {col} TYPE NUMERIC(10, 2) "
                    "USING ROUND(COALESCE({col}, 0)::numeric, 2);"
                ).format(
                    tbl=sql.Identifier(tbl_name),
                    col=sql.Identifier(col_name),
                )
            )

        logger.info("Güncelleme BAŞARILI! Faz 3 Numeric(10, 2) dönüşümü, Toros Tamirhane ve Çift Kasa Virman tabloları tamamlandı.")

        # --- FAZ 5.5: BAĞIMSIZ TOROS SERVİS CRM & PROFESYONEL ARAÇ KABUL ---
        logger.info("Faz 5.5: Bağımsız toros_customers, toros_customer_transactions, toros_vehicles ve gelişmiş WorkOrder kolonları uygulanıyor...")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS toros_customers (
            id SERIAL PRIMARY KEY,
            customer_type VARCHAR(20) NOT NULL DEFAULT 'INDIVIDUAL',
            full_name VARCHAR(150) NOT NULL,
            phone VARCHAR(30),
            secondary_phone VARCHAR(30),
            tax_number VARCHAR(30),
            tax_office VARCHAR(100),
            email VARCHAR(100),
            company_name VARCHAR(150),
            address TEXT,
            notes TEXT,
            balance NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            linked_onpar_customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
            is_deleted BOOLEAN DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_toros_customers_full_name ON toros_customers(full_name);
        CREATE INDEX IF NOT EXISTS idx_toros_customers_phone ON toros_customers(phone);
        CREATE INDEX IF NOT EXISTS idx_toros_customers_type ON toros_customers(customer_type);
        CREATE INDEX IF NOT EXISTS idx_toros_customers_company ON toros_customers(company_name);
        CREATE INDEX IF NOT EXISTS idx_toros_customers_linked_onpar ON toros_customers(linked_onpar_customer_id);
        CREATE INDEX IF NOT EXISTS idx_toros_customers_deleted ON toros_customers(is_deleted);
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS toros_customer_transactions (
            id SERIAL PRIMARY KEY,
            toros_customer_id INTEGER NOT NULL REFERENCES toros_customers(id) ON DELETE CASCADE,
            work_order_id INTEGER REFERENCES work_orders(id) ON DELETE SET NULL,
            transaction_type VARCHAR(30) NOT NULL,
            amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            payment_method VARCHAR(50) NOT NULL DEFAULT 'Nakit',
            description TEXT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_toros_cust_tx_cust ON toros_customer_transactions(toros_customer_id);
        CREATE INDEX IF NOT EXISTS idx_toros_cust_tx_wo ON toros_customer_transactions(work_order_id);
        CREATE INDEX IF NOT EXISTS idx_toros_cust_tx_type ON toros_customer_transactions(transaction_type);
        CREATE INDEX IF NOT EXISTS idx_toros_cust_tx_created ON toros_customer_transactions(created_at);
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS toros_vehicles (
            id SERIAL PRIMARY KEY,
            plate VARCHAR(20) NOT NULL UNIQUE,
            toros_customer_id INTEGER REFERENCES toros_customers(id) ON DELETE SET NULL,
            brand VARCHAR(100) NOT NULL,
            model VARCHAR(100) NOT NULL,
            year INTEGER,
            vin VARCHAR(50),
            engine_code VARCHAR(50),
            fuel_type VARCHAR(30),
            color VARCHAR(50),
            last_km INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_toros_vehicles_plate ON toros_vehicles(plate);
        CREATE INDEX IF NOT EXISTS idx_toros_vehicles_customer ON toros_vehicles(toros_customer_id);
        CREATE INDEX IF NOT EXISTS idx_toros_vehicles_brand ON toros_vehicles(brand);
        CREATE INDEX IF NOT EXISTS idx_toros_vehicles_vin ON toros_vehicles(vin);
        """)

        # Mevcut legacy vehicles kayıtlarını veri kaybı olmadan toros_vehicles tablosuna kopyala (ID korunarak)
        cursor.execute("""
        INSERT INTO toros_vehicles (id, plate, brand, model, year, vin, engine_code, fuel_type, color, last_km, notes, created_at, updated_at)
        SELECT
            v.id,
            UPPER(REGEXP_REPLACE(v.plate_number, '\\s+', '', 'g')),
            v.brand,
            v.model,
            v.model_year,
            v.vin_number,
            v.engine_code,
            v.fuel_type,
            v.color,
            COALESCE(v.mileage, 0),
            v.notes,
            v.created_at,
            v.updated_at
        FROM vehicles v
        ON CONFLICT (plate) DO NOTHING;
        """)
        cursor.execute("""
        SELECT setval(
            pg_get_serial_sequence('toros_vehicles', 'id'),
            GREATEST(COALESCE((SELECT MAX(id) FROM toros_vehicles), 0), 1),
            (SELECT COUNT(*) > 0 FROM toros_vehicles)
        );
        """)

        # WorkOrders tablosu: customer_id opsiyonel, vehicle_id -> toros_vehicles(id), toros_customer_id ve kabul kolonları
        cursor.execute("ALTER TABLE work_orders ALTER COLUMN customer_id DROP NOT NULL;")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS toros_customer_id INTEGER REFERENCES toros_customers(id) ON DELETE SET NULL;")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS guest_customer_name VARCHAR(150);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS guest_customer_phone VARCHAR(30);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS service_type VARCHAR(50) DEFAULT 'ARIZA_ONARIM';")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS priority VARCHAR(20) NOT NULL DEFAULT 'NORMAL';")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS fuel_level VARCHAR(30);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS delivered_by_name VARCHAR(150);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS delivered_by_phone VARCHAR(30);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS estimated_delivery_at TIMESTAMP WITH TIME ZONE;")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS estimated_cost NUMERIC(10, 2);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS intake_notes TEXT;")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS payment_status VARCHAR(30) NOT NULL DEFAULT 'UNPAID';")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")

        # work_orders.vehicle_id FK'sini güvenli biçimde toros_vehicles(id) üzerine taşı
        cursor.execute("""
        DO $$
        DECLARE
            fk_name TEXT;
        BEGIN
            SELECT tc.constraint_name INTO fk_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name
            JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name = tc.constraint_name
            WHERE tc.table_name = 'work_orders'
              AND tc.constraint_type = 'FOREIGN KEY'
              AND kcu.column_name = 'vehicle_id'
              AND ccu.table_name = 'vehicles'
            LIMIT 1;

            IF fk_name IS NOT NULL THEN
                EXECUTE format('ALTER TABLE work_orders DROP CONSTRAINT %I', fk_name);
            END IF;

            IF NOT EXISTS (
                SELECT 1
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name
                JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name = tc.constraint_name
                WHERE tc.table_name = 'work_orders'
                  AND tc.constraint_type = 'FOREIGN KEY'
                  AND kcu.column_name = 'vehicle_id'
                  AND ccu.table_name = 'toros_vehicles'
            ) THEN
                ALTER TABLE work_orders
                ADD CONSTRAINT fk_work_orders_toros_vehicle
                FOREIGN KEY (vehicle_id) REFERENCES toros_vehicles(id) ON DELETE SET NULL;
            END IF;
        END $$;
        """)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_orders_toros_customer ON work_orders(toros_customer_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_orders_priority ON work_orders(priority);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_orders_service_type ON work_orders(service_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_work_orders_payment_status ON work_orders(payment_status);")

        # --- FAZ 7: KURUMSAL MUHASEBE, MALİYET SNAPSHOT VE ÇİFT KASA GÖÇÜ ---
        logger.info("Faz 7: Maliyet snapshot ve Çift Kasa (TOROS_KASA + ONPAR_KASA) sütunları güncelleniyor...")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS unit_buy_price NUMERIC(10, 2);")
        cursor.execute("ALTER TABLE work_order_items ADD COLUMN IF NOT EXISTS unit_cost NUMERIC(10, 2) DEFAULT 0.00;")
        cursor.execute("ALTER TABLE customer_transactions ADD COLUMN IF NOT EXISTS ledger_type VARCHAR(20) DEFAULT 'ONPAR';")
        cursor.execute("""
            INSERT INTO toros_kasa (name, balance, currency, description)
            VALUES ('TOROS_KASA', 0.00, 'TRY', 'Toros Oto Servis & Tamirhane Ana Kasası')
            ON CONFLICT (name) DO NOTHING;
        """)
        cursor.execute("""
            INSERT INTO toros_kasa (name, balance, currency, description)
            VALUES ('ONPAR_KASA', 0.00, 'TRY', 'On-Par Yedek Parça Ana Kasası')
            ON CONFLICT (name) DO NOTHING;
        """)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS cash_transactions (
            id SERIAL PRIMARY KEY,
            register_name VARCHAR(50) NOT NULL,
            direction VARCHAR(10) NOT NULL,
            amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            balance_after NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            transaction_type VARCHAR(60) NOT NULL,
            payment_method VARCHAR(50) NOT NULL DEFAULT 'Nakit',
            reference_type VARCHAR(50),
            reference_id INTEGER,
            description TEXT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cash_tx_register ON cash_transactions(register_name);
        CREATE INDEX IF NOT EXISTS idx_cash_tx_direction ON cash_transactions(direction);
        CREATE INDEX IF NOT EXISTS idx_cash_tx_type ON cash_transactions(transaction_type);
        CREATE INDEX IF NOT EXISTS idx_cash_tx_created ON cash_transactions(created_at);
        """)

        logger.info("Faz 7 Veritabanı göçü BAŞARILI!")

        # --- FAZ 8: TOROS VİRMAN SATIŞ DEFTERİ & ÇİFT KASA TAHSİLAT (TERS VİRMAN) GÖÇÜ ---
        logger.info("Faz 8: sale_records (TOROS_VIRMAN), work_orders ve toros_customer_transactions çift kasa sütunları ekleniyor...")
        cursor.execute("ALTER TABLE sale_records ALTER COLUMN payment_method TYPE VARCHAR(50);")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS sale_type VARCHAR(30) NOT NULL DEFAULT 'RETAIL';")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS work_order_id INTEGER REFERENCES work_orders(id) ON DELETE SET NULL;")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS work_order_item_id INTEGER REFERENCES work_order_items(id) ON DELETE SET NULL;")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS intercompany_tx_id INTEGER REFERENCES intercompany_transactions(id) ON DELETE SET NULL;")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS vehicle_plate VARCHAR(20);")
        cursor.execute("ALTER TABLE sale_records ADD COLUMN IF NOT EXISTS buyer_name VARCHAR(150);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sale_records_sale_type ON sale_records(sale_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sale_records_work_order_id ON sale_records(work_order_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sale_records_work_order_item_id ON sale_records(work_order_item_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sale_records_ic_tx_id ON sale_records(intercompany_tx_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sale_records_vehicle_plate ON sale_records(vehicle_plate);")

        cursor.execute("ALTER TABLE toros_customer_transactions ADD COLUMN IF NOT EXISTS target_register VARCHAR(50) DEFAULT 'TOROS_KASA';")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS toros_kasa_paid_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS onpar_kasa_paid_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS last_payment_method VARCHAR(50);")
        cursor.execute("ALTER TABLE work_orders ADD COLUMN IF NOT EXISTS last_payment_register VARCHAR(50);")
        cursor.execute("""
            UPDATE work_orders
            SET toros_kasa_paid_amount = paid_amount
            WHERE paid_amount > 0 AND toros_kasa_paid_amount = 0 AND onpar_kasa_paid_amount = 0;
        """)
        logger.info("Faz 8 Veritabanı göçü BAŞARILI!")
        
    except Exception as e:
        logger.error(f"Güncelleme sırasında hata oluştu: {e}")
    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()

if __name__ == "__main__":
    update_database()
