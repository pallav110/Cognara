"""Check connections table schema and suggest fix"""
import pymysql
import os
from dotenv import load_dotenv

load_dotenv()

# Connect to database
conn = pymysql.connect(
    host=os.getenv('DB_HOST'),
    port=int(os.getenv('DB_PORT', 3306)),
    user=os.getenv('DB_USER'),
    password=os.getenv('DB_PASSWORD'),
    database=os.getenv('DB_NAME')
)

cursor = conn.cursor()

print("="*80)
print("CONNECTIONS TABLE SCHEMA AUDIT")
print("="*80)

# Check current columns
cursor.execute("SHOW COLUMNS FROM connections")
columns = cursor.fetchall()

print("\nCurrent columns:")
print("-"*80)
print(f"{'Column Name':<30} {'Type':<25} {'Null':<8} {'Key':<8}")
print("-"*80)

column_names = []
for col in columns:
    column_names.append(col[0])
    print(f"{col[0]:<30} {col[1]:<25} {col[2]:<8} {col[3]:<8}")

print("\n" + "="*80)

# Check if company_code exists
if 'company_code' in column_names:
    print("RESULT: company_code column EXISTS")
    print("Issue might be elsewhere (caching, wrong DB connection)")
else:
    print("RESULT: company_code column MISSING")
    print("\nRECOMMENDED FIX (production-safe):")
    print("-"*80)

    # Check if there's a similar column
    similar = [c for c in column_names if 'company' in c.lower()]

    if similar:
        print(f"Found similar column(s): {', '.join(similar)}")
        print("\nOption A: Column might be named differently")
        print("  Check models.py Connection class - update field name")
    else:
        print("No similar columns found.")
        print("\nOption B: Add missing column (SAFE - allows NULL):")
        print("\nSQL Migration:")
        print("```sql")
        print("-- Add company_code column (nullable for backward compatibility)")
        print("ALTER TABLE connections")
        print("  ADD COLUMN company_code VARCHAR(50) NULL")
        print("  AFTER user_id;")
        print("")
        print("-- Add index for performance")
        print("ALTER TABLE connections")
        print("  ADD INDEX idx_company_code (company_code);")
        print("")
        print("-- Optional: Populate from existing data if user has company")
        print("-- UPDATE connections c")
        print("-- JOIN users u ON c.user_id = u.id")
        print("-- JOIN companies co ON u.company_id = co.id")
        print("-- SET c.company_code = co.code")
        print("-- WHERE c.company_code IS NULL;")
        print("```")

        print("\nWould you like to execute the migration? (y/n): ", end='')

cursor.close()
conn.close()

print("\n" + "="*80)
