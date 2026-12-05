"""Quick API verification script."""
from app.db.session import engine
from sqlalchemy.orm import Session
from app.services import list_events
from app.discovery.lifecycle import expire_past_events
from datetime import datetime, timezone

now = datetime.now(timezone.utc)
with Session(engine) as db:
    # First run expiry sweep
    expired = expire_past_events(db)
    print(f'Expiry sweep: {expired} events expired')

    # Test the public list_events (what users see)
    items, total = list_events(db, published_only=True, limit=20)
    print(f'\nPublic /events: {total} total events visible to users')
    for ev in items[:5]:
        date_str = str(ev.start_date.date()) if ev.start_date else "?"
        print(f'  [{ev.id}] {ev.title[:55]} | {date_str}')

    # Test with time=upcoming
    items2, total2 = list_events(db, published_only=True, time='upcoming', limit=10)
    print(f'\nUpcoming events: {total2}')

    # Test with category filter
    items3, total3 = list_events(db, published_only=True, category_slug='technology-hackathons', limit=10)
    print(f'Technology hackathons: {total3}')

    # Test search
    items4, total4 = list_events(db, published_only=True, search='hackathon', limit=10)
    print(f'Search hackathon: {total4}')

    # Test city filter
    items5, total5 = list_events(db, published_only=True, city='Chennai', limit=10)
    print(f'Chennai events: {total5}')

    # Test workshops
    items6, total6 = list_events(db, published_only=True, category_slug='workshops-training', limit=10)
    print(f'Workshops: {total6}')

    # Featured
    items7, total7 = list_events(db, published_only=True, featured=True, limit=10)
    print(f'Featured events: {total7}')

