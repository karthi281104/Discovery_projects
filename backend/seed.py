import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.db.session import engine
from app.models import AdminUser, Category, DiscoverySource, Event, Location, VerifiedOrganizer

CATEGORIES = [
    {
        "name": "Technology & Hackathons",
        "slug": "technology-hackathons",
        "description": "Hackathons, tech conferences, coding contests, and open source meetups.",
    },
    {
        "name": "Cultural & Arts",
        "slug": "cultural-arts",
        "description": "Tamil literature, music, dance, theatre, and heritage events.",
    },
    {
        "name": "Business & Startups",
        "slug": "business-startups",
        "description": "Entrepreneurship, pitch fests, networking, and investor summits.",
    },
    {
        "name": "Academic & Research",
        "slug": "academic-research",
        "description": "College symposiums, paper presentations, and academic seminars.",
    },
    {
        "name": "Workshops & Training",
        "slug": "workshops-training",
        "description": "Skill development, hands-on masterclasses, and bootcamps.",
    },
    {
        "name": "Sports & Fitness",
        "slug": "sports-fitness",
        "description": "Marathons, tournaments, traditional Tamil sports, and athletics.",
    },
    {
        "name": "Community & Social",
        "slug": "community-social",
        "description": "Volunteering, NGO initiatives, youth forums, and civic meetups.",
    },
]

# Verified venues with physical addresses
VERIFIED_VENUES = [
    {
        "name": "Chennai Trade Centre",
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "address": "CTC Complex, Mount Poonamallee Road, Nandambakkam, Chennai, Tamil Nadu 600089",
        "is_verified_venue": True,
    },
    {
        "name": "IIT Madras Research Park",
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "address": "Kanagam Road, Taramani, Chennai, Tamil Nadu 600113",
        "is_verified_venue": True,
    },
    {
        "name": "CODISSIA Trade Fair Complex",
        "city": "Coimbatore",
        "district": "Coimbatore",
        "state": "Tamil Nadu",
        "address": "G.V. Fair Grounds, Avinashi Road, Civil Aerodrome Post, Coimbatore, Tamil Nadu 641014",
        "is_verified_venue": True,
    },
    {
        "name": "Kalaivanar Arangam",
        "city": "Chennai",
        "district": "Chennai",
        "state": "Tamil Nadu",
        "address": "Wallajah Road, Chepauk, Triplicane, Chennai, Tamil Nadu 600002",
        "is_verified_venue": True,
    },
    {
        "name": "Madurai Corporation Convention Hall",
        "city": "Madurai",
        "district": "Madurai",
        "state": "Tamil Nadu",
        "address": "Aringar Anna Maligai, Tallakulam, Madurai, Tamil Nadu 625002",
        "is_verified_venue": True,
    },
]

# District / City entries representing geographic areas (not specific physical venues)
DISTRICT_LOCATIONS = [
    {"name": "Chennai Central Hub", "city": "Chennai", "district": "Chennai"},
    {"name": "Coimbatore City Hub", "city": "Coimbatore", "district": "Coimbatore"},
    {"name": "Pollachi Hub", "city": "Pollachi", "district": "Coimbatore"},
    {"name": "Madurai City Hub", "city": "Madurai", "district": "Madurai"},
    {"name": "Tiruchirappalli Hub", "city": "Tiruchirappalli", "district": "Tiruchirappalli"},
    {"name": "Salem Hub", "city": "Salem", "district": "Salem"},
    {"name": "Tirunelveli Hub", "city": "Tirunelveli", "district": "Tirunelveli"},
    {"name": "Erode Hub", "city": "Erode", "district": "Erode"},
    {"name": "Vellore Hub", "city": "Vellore", "district": "Vellore"},
    {"name": "Thanjavur Hub", "city": "Thanjavur", "district": "Thanjavur"},
    {"name": "Kanchipuram Hub", "city": "Kanchipuram", "district": "Kanchipuram"},
    {"name": "Tambaram Hub", "city": "Tambaram", "district": "Chengalpattu"},
    {"name": "Chengalpattu Hub", "city": "Chengalpattu", "district": "Chengalpattu"},
    {"name": "Tiruppur Hub", "city": "Tiruppur", "district": "Tiruppur"},
    {"name": "Dindigul Hub", "city": "Dindigul", "district": "Dindigul"},
    {"name": "Cuddalore Hub", "city": "Cuddalore", "district": "Cuddalore"},
    {"name": "Thoothukudi Hub", "city": "Thoothukudi", "district": "Thoothukudi"},
    {"name": "Nagercoil Hub", "city": "Nagercoil", "district": "Kanyakumari"},
    {"name": "Hosur Hub", "city": "Hosur", "district": "Krishnagiri"},
    {"name": "Krishnagiri Hub", "city": "Krishnagiri", "district": "Krishnagiri"},
    {"name": "Dharmapuri Hub", "city": "Dharmapuri", "district": "Dharmapuri"},
    {"name": "Namakkal Hub", "city": "Namakkal", "district": "Namakkal"},
    {"name": "Karur Hub", "city": "Karur", "district": "Karur"},
    {"name": "Theni Hub", "city": "Theni", "district": "Theni"},
    {"name": "Sivakasi Hub", "city": "Sivakasi", "district": "Virudhunagar"},
    {"name": "Virudhunagar Hub", "city": "Virudhunagar", "district": "Virudhunagar"},
    {"name": "Ramanathapuram Hub", "city": "Ramanathapuram", "district": "Ramanathapuram"},
    {"name": "Karaikudi Hub", "city": "Karaikudi", "district": "Sivaganga"},
    {"name": "Sivaganga Hub", "city": "Sivaganga", "district": "Sivaganga"},
    {"name": "Pudukkottai Hub", "city": "Pudukkottai", "district": "Pudukkottai"},
    {"name": "Tiruvarur Hub", "city": "Tiruvarur", "district": "Tiruvarur"},
    {"name": "Nagapattinam Hub", "city": "Nagapattinam", "district": "Nagapattinam"},
    {"name": "Mayiladuthurai Hub", "city": "Mayiladuthurai", "district": "Mayiladuthurai"},
    {"name": "Ariyalur Hub", "city": "Ariyalur", "district": "Ariyalur"},
    {"name": "Perambalur Hub", "city": "Perambalur", "district": "Perambalur"},
    {"name": "Tiruvannamalai Hub", "city": "Tiruvannamalai", "district": "Tiruvannamalai"},
    {"name": "Viluppuram Hub", "city": "Viluppuram", "district": "Viluppuram"},
    {"name": "Kallakurichi Hub", "city": "Kallakurichi", "district": "Kallakurichi"},
    {"name": "Ranipet Hub", "city": "Ranipet", "district": "Ranipet"},
    {"name": "Tirupathur Hub", "city": "Tirupathur", "district": "Tirupathur"},
    {"name": "Tenkasi Hub", "city": "Tenkasi", "district": "Tenkasi"},
    {"name": "Udhagamandalam Hub", "city": "Udhagamandalam", "district": "Nilgiris"},
    {"name": "Tiruvallur Hub", "city": "Tiruvallur", "district": "Tiruvallur"},
]


def seed_database(populate_sample_event: bool = False) -> None:
    with Session(engine) as db:
        # 1. Admin user - only in non-production or if safe credentials provided
        is_prod = settings.app_env.lower() == "production"
        if not is_prod or settings.admin_password not in {"change-me", "admin"}:
            admin = db.scalar(select(AdminUser).where(AdminUser.email == settings.admin_email))
            if not admin:
                admin = AdminUser(
                    email=settings.admin_email,
                    password_hash=hash_password(settings.admin_password),
                    is_active=True,
                )
                db.add(admin)
                print(f"Created admin user: {settings.admin_email}")

        # 2. Categories (idempotent)
        cat_map = {}
        for cat_info in CATEGORIES:
            cat = db.scalar(select(Category).where(Category.slug == cat_info["slug"]))
            if not cat:
                cat = Category(
                    name=cat_info["name"],
                    slug=cat_info["slug"],
                    description=cat_info["description"],
                    is_active=True,
                )
                db.add(cat)
                db.flush()
                print(f"Created category: {cat.name}")
            cat_map[cat.slug] = cat

        # 3. Verified venues (idempotent)
        loc_map = {}
        for venue_info in VERIFIED_VENUES:
            loc = db.scalar(
                select(Location).where(
                    Location.name == venue_info["name"],
                    Location.city == venue_info["city"],
                )
            )
            if not loc:
                loc = Location(
                    name=venue_info["name"],
                    city=venue_info["city"],
                    district=venue_info.get("district"),
                    state="Tamil Nadu",
                    address=venue_info.get("address"),
                    is_active=True,
                    is_verified_venue=True,
                )
                db.add(loc)
                db.flush()
                print(f"Created verified venue: {loc.name} ({loc.city})")
            else:
                loc.is_verified_venue = True
                loc.address = venue_info.get("address")
            loc_map[loc.name] = loc

        # 4. Regional district locations without speculative addresses (idempotent)
        for dist_info in DISTRICT_LOCATIONS:
            loc = db.scalar(
                select(Location).where(
                    Location.name == dist_info["name"],
                    Location.city == dist_info["city"],
                )
            )
            if not loc:
                loc = Location(
                    name=dist_info["name"],
                    city=dist_info["city"],
                    district=dist_info.get("district"),
                    state="Tamil Nadu",
                    address=None,
                    is_active=True,
                    is_verified_venue=False,
                )
                db.add(loc)
                db.flush()

        # 5. Development sample events (strictly non-production)
        is_dev = settings.app_env.lower() in {"development", "dev", "local", "test"}
        if populate_sample_event and is_dev:
            now = datetime.now(timezone.utc)
            tech_cat = cat_map.get("technology-hackathons") or db.scalars(select(Category)).first()
            academic_cat = cat_map.get("academic-research") or db.scalars(select(Category)).first()
            workshop_cat = cat_map.get("workshops-training") or db.scalars(select(Category)).first()
            startup_cat = cat_map.get("business-startups") or db.scalars(select(Category)).first()
            cultural_cat = cat_map.get("cultural-arts") or db.scalars(select(Category)).first()
            ctc_loc = loc_map.get("Chennai Trade Centre") or db.scalars(select(Location)).first()
            iit_loc = loc_map.get("IIT Madras Research Park") or db.scalars(select(Location)).first()
            codissia_loc = loc_map.get("CODISSIA Trade Fair Complex") or db.scalars(select(Location)).first()

            sample_events = [
                {
                    "title": "Tamil Nadu AI & Open Source Hackathon 2026",
                    "slug": "tamil-nadu-ai-open-source-hackathon-2026",
                    "short_description": "Build groundbreaking AI and open source solutions addressing real-world challenges in Tamil Nadu.",
                    "description": "Join developers, students, researchers, and technologists from across Tamil Nadu for an intensive 36-hour hackathon. Mentors from premier tech firms will guide teams in creating open source AI solutions for regional language processing, agriculture, public healthcare, and sustainable transit.",
                    "organizer_name": "Tamil Nadu Tech Developers Collective",
                    "organizer_website": "https://example.com/tamil-tech",
                    "registration_url": "https://example.com/hackathon/register",
                    "official_website": "https://example.com/hackathon",
                    "banner_url": "https://images.unsplash.com/photo-1531482615713-2afd69097998?auto=format&fit=crop&w=1200&q=80",
                    "contact_email": "contact@tamiltechcollective.org",
                    "event_type": "hackathon",
                    "mode": "hybrid",
                    "start_date": now + timedelta(days=14),
                    "end_date": now + timedelta(days=16),
                    "registration_deadline": now + timedelta(days=10),
                    "starts_at": now + timedelta(days=14),
                    "ends_at": now + timedelta(days=16),
                    "organizer": "Tamil Nadu Tech Developers Collective",
                    "ticket_url": "https://example.com/hackathon/register",
                    "image_url": "https://images.unsplash.com/photo-1531482615713-2afd69097998?auto=format&fit=crop&w=1200&q=80",
                    "state": "Tamil Nadu",
                    "district": "Chennai",
                    "city": "Chennai",
                    "venue": "Chennai Trade Centre, Nandambakkam",
                    "eligibility": "Open to students, researchers, startup founders, and working professionals across India.",
                    "participation_fee": 0.0,
                    "currency": "INR",
                    "tags": ["AI", "Open Source", "Hackathon", "Innovation", "Tamil Nadu"],
                    "status": "published",
                    "is_published": True,
                    "is_featured": True,
                    "category_id": tech_cat.id if tech_cat else None,
                    "location_id": ctc_loc.id if ctc_loc else None,
                },
                {
                    "title": "Coimbatore International Tech Symposium 2027",
                    "slug": "coimbatore-international-tech-symposium-2027",
                    "short_description": "Annual technical symposium featuring paper presentations, coding contests, and industry talks.",
                    "description": "The Coimbatore International Tech Symposium brings together engineering students, faculty, and industry professionals for two days of technical paper presentations, coding competitions, and keynote sessions on emerging technologies.",
                    "organizer_name": "PSG College of Technology",
                    "organizer_website": "https://example.com/psgtech",
                    "registration_url": "https://example.com/psg-symposium/register",
                    "official_website": "https://example.com/psg-symposium",
                    "banner_url": "https://images.unsplash.com/photo-1540567471517-2a2c8b7b5f63?auto=format&fit=crop&w=1200&q=80",
                    "contact_email": "symposium@psgtech.ac.in",
                    "event_type": "symposium",
                    "mode": "offline",
                    "start_date": now + timedelta(days=30),
                    "end_date": now + timedelta(days=31),
                    "registration_deadline": now + timedelta(days=20),
                    "starts_at": now + timedelta(days=30),
                    "ends_at": now + timedelta(days=31),
                    "organizer": "PSG College of Technology",
                    "ticket_url": "https://example.com/psg-symposium/register",
                    "image_url": "https://images.unsplash.com/photo-1540567471517-2a2c8b7b5f63?auto=format&fit=crop&w=1200&q=80",
                    "state": "Tamil Nadu",
                    "district": "Coimbatore",
                    "city": "Coimbatore",
                    "venue": "PSG Tech Campus, Peelamedu",
                    "eligibility": "Open to all engineering and arts & science college students in Tamil Nadu.",
                    "participation_fee": 150.0,
                    "currency": "INR",
                    "tags": ["Symposium", "Technical", "Paper Presentation", "Coding", "Coimbatore"],
                    "status": "published",
                    "is_published": True,
                    "is_featured": False,
                    "category_id": academic_cat.id if academic_cat else None,
                    "location_id": None,
                },
                {
                    "title": "Madurai Women in Tech Workshop 2027",
                    "slug": "madurai-women-in-tech-workshop-2027",
                    "short_description": "Hands-on workshop on web development and career guidance for women in technology.",
                    "description": "A full-day hands-on workshop introducing HTML, CSS, JavaScript, and React fundamentals, plus career mentoring sessions for women pursuing technology careers in Madurai and surrounding districts.",
                    "organizer_name": "Madurai Women Techmakers",
                    "organizer_website": "https://example.com/madurai-wtw",
                    "registration_url": "https://example.com/madurai-wtw/register",
                    "official_website": "https://example.com/madurai-wtw",
                    "banner_url": "https://images.unsplash.com/photo-1573496359142-b8d87734a5a2?auto=format&fit=crop&w=1200&q=80",
                    "contact_email": "hello@maduraiwtw.org",
                    "event_type": "workshop",
                    "mode": "offline",
                    "start_date": now + timedelta(days=45),
                    "end_date": now + timedelta(days=45),
                    "registration_deadline": now + timedelta(days=35),
                    "starts_at": now + timedelta(days=45),
                    "ends_at": now + timedelta(days=45),
                    "organizer": "Madurai Women Techmakers",
                    "ticket_url": "https://example.com/madurai-wtw/register",
                    "image_url": "https://images.unsplash.com/photo-1573496359142-b8d87734a5a2?auto=format&fit=crop&w=1200&q=80",
                    "state": "Tamil Nadu",
                    "district": "Madurai",
                    "city": "Madurai",
                    "venue": "Madurai Corporation Convention Hall",
                    "eligibility": "Open to women students and professionals in technology.",
                    "participation_fee": 0.0,
                    "currency": "INR",
                    "tags": ["Workshop", "Web Development", "Women in Tech", "Madurai"],
                    "status": "published",
                    "is_published": True,
                    "is_featured": False,
                    "category_id": workshop_cat.id if workshop_cat else None,
                    "location_id": None,
                },
                {
                    "title": "Chennai Startup Pitch Fest 2027",
                    "slug": "chennai-startup-pitch-fest-2027",
                    "short_description": "Startup pitch competition with investor panel and seed funding opportunities.",
                    "description": "Chennai's premier startup pitch fest where early-stage founders pitch to angel investors and venture capitalists. Winners receive seed funding, mentorship, and incubator placement.",
                    "organizer_name": "StartupTN Chennai Chapter",
                    "organizer_website": "https://example.com/startuptn-chennai",
                    "registration_url": "https://example.com/startuptn-chennai/pitchfest",
                    "official_website": "https://example.com/startuptn-chennai",
                    "banner_url": "https://images.unsplash.com/photo-1556761175-5973dc0f32e7?auto=format&fit=crop&w=1200&q=80",
                    "contact_email": "pitchfest@startuptn.in",
                    "event_type": "startup",
                    "mode": "offline",
                    "start_date": now + timedelta(days=60),
                    "end_date": now + timedelta(days=61),
                    "registration_deadline": now + timedelta(days=45),
                    "starts_at": now + timedelta(days=60),
                    "ends_at": now + timedelta(days=61),
                    "organizer": "StartupTN Chennai Chapter",
                    "ticket_url": "https://example.com/startuptn-chennai/pitchfest",
                    "image_url": "https://images.unsplash.com/photo-1556761175-5973dc0f32e7?auto=format&fit=crop&w=1200&q=80",
                    "state": "Tamil Nadu",
                    "district": "Chennai",
                    "city": "Chennai",
                    "venue": "IIT Madras Research Park, Taramani",
                    "eligibility": "Open to Tamil Nadu-based startups with a working prototype.",
                    "participation_fee": 500.0,
                    "currency": "INR",
                    "tags": ["Startup", "Pitch", "Investor", "Funding", "Chennai"],
                    "status": "published",
                    "is_published": True,
                    "is_featured": False,
                    "category_id": startup_cat.id if startup_cat else None,
                    "location_id": iit_loc.id if iit_loc else None,
                },
                {
                    "title": "Tamil Heritage Cultural Festival 2027",
                    "slug": "tamil-heritage-cultural-festival-2027",
                    "short_description": "Celebration of Tamil literature, music, dance, and traditional arts.",
                    "description": "A three-day cultural festival showcasing Tamil literature, classical music, Bharatanatyam, folk dances, and traditional crafts from across Tamil Nadu.",
                    "organizer_name": "Tamil Literature Association",
                    "organizer_website": "https://example.com/tamil-lit-assoc",
                    "registration_url": "https://example.com/tamil-lit-assoc/festival",
                    "official_website": "https://example.com/tamil-lit-assoc",
                    "banner_url": "https://images.unsplash.com/photo-15331557237-2a2c8b7b5f63?auto=format&fit=crop&w=1200&q=80",
                    "contact_email": "festival@tamillit.org",
                    "event_type": "other",
                    "mode": "offline",
                    "start_date": now + timedelta(days=90),
                    "end_date": now + timedelta(days=92),
                    "registration_deadline": now + timedelta(days=75),
                    "starts_at": now + timedelta(days=90),
                    "ends_at": now + timedelta(days=92),
                    "organizer": "Tamil Literature Association",
                    "ticket_url": "https://example.com/tamil-lit-assoc/festival",
                    "image_url": "https://images.unsplash.com/photo-15331557237-2a2c8b7b5f63?auto=format&fit=crop&w=1200&q=80",
                    "state": "Tamil Nadu",
                    "district": "Chennai",
                    "city": "Chennai",
                    "venue": "Kalaivanar Arangam, Triplicane",
                    "eligibility": "Open to all art and culture enthusiasts.",
                    "participation_fee": 100.0,
                    "currency": "INR",
                    "tags": ["Cultural", "Tamil", "Music", "Dance", "Heritage"],
                    "status": "published",
                    "is_published": True,
                    "is_featured": False,
                    "category_id": cultural_cat.id if cultural_cat else None,
                    "location_id": None,
                },
                {
                    "title": "Salem Open Source AI Hackathon 2027",
                    "slug": "salem-open-source-ai-hackathon-2027",
                    "short_description": "Regional AI hackathon focused on agriculture and rural technology solutions.",
                    "description": "A weekend hackathon in Salem bringing together developers to build AI-powered solutions for agriculture, healthcare, and rural connectivity challenges in western Tamil Nadu.",
                    "organizer_name": "Salem Tech Community",
                    "organizer_website": "https://example.com/salem-tech",
                    "registration_url": "https://example.com/salem-tech/ai-hackathon",
                    "official_website": "https://example.com/salem-tech",
                    "banner_url": "https://images.unsplash.com/photo-1531482615713-2afd69097998?auto=format&fit=crop&w=1200&q=80",
                    "contact_email": "hello@salemtech.org",
                    "event_type": "hackathon",
                    "mode": "offline",
                    "start_date": now + timedelta(days=120),
                    "end_date": now + timedelta(days=121),
                    "registration_deadline": now + timedelta(days=100),
                    "starts_at": now + timedelta(days=120),
                    "ends_at": now + timedelta(days=121),
                    "organizer": "Salem Tech Community",
                    "ticket_url": "https://example.com/salem-tech/ai-hackathon",
                    "image_url": "https://images.unsplash.com/photo-1531482615713-2afd69097998?auto=format&fit=crop&w=1200&q=80",
                    "state": "Tamil Nadu",
                    "district": "Salem",
                    "city": "Salem",
                    "venue": "CODISSIA Trade Fair Complex, Coimbatore",
                    "eligibility": "Open to students and professionals from Salem, Erode, Namakkal, and Dharmapuri districts.",
                    "participation_fee": 0.0,
                    "currency": "INR",
                    "tags": ["AI", "Open Source", "Hackathon", "Agriculture", "Salem"],
                    "status": "published",
                    "is_published": True,
                    "is_featured": False,
                    "category_id": tech_cat.id if tech_cat else None,
                    "location_id": codissia_loc.id if codissia_loc else None,
                },
            ]

            for evt_data in sample_events:
                existing = db.scalar(select(Event).where(Event.slug == evt_data["slug"]))
                if not existing:
                    sample_event = Event(**evt_data)
                    db.add(sample_event)
                    print(f"Created development sample event: {sample_event.title}")

            print(f"Created {len(sample_events)} development sample events.")

        # 6. Default Discovery Sources (idempotent, verified live Tamil Nadu & Indian event sources)
        DEFAULT_DISCOVERY_SOURCES = [
            {
                "name": "KnowAFest - College Festivals & Technical Symposiums",
                "base_url": "https://www.knowafest.com/feed.xml",
                "source_type": "rss",
                "region": "Tamil Nadu",
                "crawl_interval": 30,
                "is_enabled": True,
                "request_config": {"enrich_item_pages": True, "max_item_enrichments": 25},
            },
            {
                "name": "AllEvents - Chennai Tech Events",
                "base_url": "https://allevents.in/chennai/tech",
                "source_type": "jsonld",
                "region": "Chennai",
                "crawl_interval": 30,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "AllEvents - Chennai Workshops",
                "base_url": "https://allevents.in/chennai/workshops",
                "source_type": "jsonld",
                "region": "Chennai",
                "crawl_interval": 30,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "AllEvents - Chennai Conferences",
                "base_url": "https://allevents.in/chennai/conferences",
                "source_type": "jsonld",
                "region": "Chennai",
                "crawl_interval": 60,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "AllEvents - Coimbatore Events",
                "base_url": "https://allevents.in/coimbatore/all",
                "source_type": "jsonld",
                "region": "Coimbatore",
                "crawl_interval": 30,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "AllEvents - Madurai Events",
                "base_url": "https://allevents.in/madurai/all",
                "source_type": "jsonld",
                "region": "Madurai",
                "crawl_interval": 60,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "AllEvents - Salem Events",
                "base_url": "https://allevents.in/salem/all",
                "source_type": "jsonld",
                "region": "Salem",
                "crawl_interval": 60,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "AllEvents - Vellore Events",
                "base_url": "https://allevents.in/vellore/all",
                "source_type": "jsonld",
                "region": "Vellore",
                "crawl_interval": 60,
                "is_enabled": True,
                "request_config": {},
            },
            {
                "name": "Unstop - Open Hackathons API",
                "base_url": "https://unstop.com/api/public/opportunity/search-result?opportunity=hackathons&per_page=20&oppstatus=open",
                "source_type": "api",
                "region": "All India / Tamil Nadu",
                "crawl_interval": 60,
                "is_enabled": True,
                "request_config": {
                    "items_key": "data.data",
                    "url_prefix": "https://unstop.com/",
                    "default_event_type": "hackathon",
                },
            },
            {
                "name": "Unstop - Open Workshops & Webinars API",
                "base_url": "https://unstop.com/api/public/opportunity/search-result?opportunity=workshops&per_page=20&oppstatus=open",
                "source_type": "api",
                "region": "All India / Tamil Nadu",
                "crawl_interval": 60,
                "is_enabled": True,
                "request_config": {
                    "items_key": "data.data",
                    "url_prefix": "https://unstop.com/",
                    "default_event_type": "workshop",
                },
            },
        ]

        for src_info in DEFAULT_DISCOVERY_SOURCES:
            src = db.scalar(select(DiscoverySource).where(DiscoverySource.name == src_info["name"]))
            if not src:
                src = DiscoverySource(
                    name=src_info["name"],
                    base_url=src_info["base_url"],
                    source_type=src_info["source_type"],
                    region=src_info["region"],
                    crawl_interval=src_info["crawl_interval"],
                    is_enabled=src_info["is_enabled"],
                    request_config=src_info["request_config"],
                )
                db.add(src)
                print(f"Created discovery source: {src.name} ({src.source_type})")

        VERIFIED_ORGANIZERS = [
            {"name": "Anna University", "domain": "annauniv.edu", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
            {"name": "IIT Madras", "domain": "iitm.ac.in", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
            {"name": "NIT Trichy", "domain": "nitt.edu", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
            {"name": "StartupTN", "domain": "startuptn.in", "category": "government", "is_tamil_nadu": True, "trust_score": 1.0},
            {"name": "PSG College of Technology", "domain": "psgtech.edu", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
            {"name": "Thiagarajar College of Engineering", "domain": "tce.edu", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
            {"name": "VIT Vellore", "domain": "vit.ac.in", "category": "university", "is_tamil_nadu": True, "trust_score": 0.95},
            {"name": "SSN College of Engineering", "domain": "ssn.edu.in", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
            {"name": "SRM Institute of Science and Technology", "domain": "srmist.edu.in", "category": "university", "is_tamil_nadu": True, "trust_score": 0.95},
            {"name": "Amrita Vishwa Vidyapeetham Coimbatore", "domain": "amrita.edu", "category": "university", "is_tamil_nadu": True, "trust_score": 0.95},
            {"name": "Tamil Nadu e-Governance Agency", "domain": "tnega.tn.gov.in", "category": "government", "is_tamil_nadu": True, "trust_score": 1.0},
            {"name": "ICT Academy Tamil Nadu", "domain": "ictacademy.in", "category": "organization", "is_tamil_nadu": True, "trust_score": 0.9},
        ]

        for org_info in VERIFIED_ORGANIZERS:
            norm_name = " ".join(org_info["name"].lower().split())
            existing_org = db.scalar(
                select(VerifiedOrganizer).where(VerifiedOrganizer.domain == org_info["domain"])
            )
            if not existing_org:
                db.add(
                    VerifiedOrganizer(
                        name=org_info["name"],
                        normalized_name=norm_name,
                        domain=org_info["domain"],
                        category=org_info["category"],
                        is_tamil_nadu=org_info["is_tamil_nadu"],
                        trust_score=org_info["trust_score"],
                        is_active=True,
                    )
                )

        db.commit()
        print("Seeding completed successfully.")


if __name__ == "__main__":
    populate_dev_sample = "--sample" in sys.argv
    seed_database(populate_sample_event=populate_dev_sample)
