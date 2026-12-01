from hitl_database import SessionLocal
from hitl_models import KBVersion
from sqlalchemy import func

db = SessionLocal()

# Total versions
total = db.query(KBVersion).count()
print(f'Total versions in SQLite: {total}')

# Date range
oldest = db.query(func.min(KBVersion.timestamp)).scalar()
newest = db.query(func.max(KBVersion.timestamp)).scalar()
print(f'\nOldest version: {oldest}')
print(f'Newest version: {newest}')

# Versions by date
by_date = db.query(
    func.date(KBVersion.timestamp).label('date'),
    func.count(KBVersion.id).label('count')
).group_by(func.date(KBVersion.timestamp)).order_by('date').all()

print('\n=== Versions by Date ===')
for date, count in by_date:
    print(f'{date}: {count} versions')

# Sample versions
print('\n=== Sample Versions ===')
samples = db.query(KBVersion).order_by(KBVersion.timestamp.desc()).limit(5).all()
for v in samples:
    print(f'{v.entry_id} v{v.version_number} - "{v.change_summary}" - {v.timestamp}')

db.close()
