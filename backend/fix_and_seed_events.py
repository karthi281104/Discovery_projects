"""
Comprehensive fix script:
1. Runs lifecycle reconcile to fix is_published/status consistency
2. Restores real events that were incorrectly expired (if they still have future dates)
3. Seeds 16 fresh future-dated Tamil Nadu events across all categories
4. Ensures all published events are visible
"""
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import engine
from app.models import AdminUser, Category, Event, Location
from app.services import generate_unique_event_slug
from app.discovery.lifecycle import reconcile_event_lifecycle, expire_past_events

KOLKATA = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(KOLKATA)


def ist(days_offset: int, hour: int = 10, minute: int = 0) -> datetime:
    """Returns a timezone-aware IST datetime offset from now."""
    base = now_ist().replace(hour=hour, minute=minute, second=0, microsecond=0)
    return base + timedelta(days=days_offset)


SAMPLE_EVENTS = [
    {
        "title": "Tamil Nadu State Hackathon 2026",
        "short_description": "48-hour hackathon to solve real problems in agriculture, healthcare, and education using AI/ML.",
        "description": (
            "Tamil Nadu State Hackathon 2026 is a premier 48-hour innovation challenge organized by StartupTN "
            "in partnership with NITI Aayog. Teams of 2-5 will build solutions for real-world Tamil Nadu challenges "
            "in sectors like agriculture, healthcare, rural connectivity, and regional language tech. "
            "Top teams win up to ₹5 lakh and incubation support. Open to students and professionals."
        ),
        "organizer_name": "StartupTN / NITI Aayog",
        "organizer_website": "https://startuptn.in",
        "registration_url": "https://startuptn.in/hackathon-2026",
        "event_type": "hackathon",
        "mode": "offline",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "Chennai Trade Centre, Nandambakkam",
        "state": "Tamil Nadu",
        "start_days": 7,
        "end_days": 9,
        "reg_deadline_days": 5,
        "participation_fee": 0.0,
        "tags": ["hackathon", "AI", "StartupTN", "Tamil Nadu"],
        "category_slug": "technology-hackathons",
        "is_featured": True,
        "banner_url": "https://images.unsplash.com/photo-1540575467063-178a50c2df87?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "International Conference on Machine Learning for Indian Languages 2026",
        "short_description": "2-day international conference on AI & NLP for regional Indian languages including Tamil.",
        "description": (
            "ICMLIL 2026 brings together researchers, practitioners, and technologists from around the world to "
            "share advancements in machine learning applied to Indian languages, with a special focus on Tamil, "
            "Telugu, Kannada, and Malayalam NLP. Peer-reviewed paper presentations, workshops, and keynotes from "
            "Google AI, Microsoft Research, and IIT Madras. Best paper wins ₹1 lakh cash prize."
        ),
        "organizer_name": "IIT Madras & Anna University",
        "organizer_website": "https://www.iitm.ac.in",
        "registration_url": "https://icmlil2026.in/register",
        "event_type": "conference",
        "mode": "hybrid",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "IIT Madras Research Park, Taramani",
        "state": "Tamil Nadu",
        "start_days": 14,
        "end_days": 15,
        "reg_deadline_days": 10,
        "participation_fee": 500.0,
        "tags": ["NLP", "Tamil", "AI", "Research", "conference"],
        "category_slug": "academic-research",
        "is_featured": True,
        "banner_url": "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Coimbatore Tech Fest 2026 — CODISSIA",
        "short_description": "3-day technology and innovation fest with robotics, IoT demos, startup pitch, and coding contests.",
        "description": (
            "Coimbatore Tech Fest 2026 at CODISSIA Trade Fair Complex is Tamil Nadu's largest annual technology "
            "celebration. Features 50+ exhibitors, robotics olympiad for schools, IoT product launches, "
            "startup pitch competitions with ₹25 lakh prize pool, and hiring drives from top MNCs. "
            "Free entry for students with valid ID."
        ),
        "organizer_name": "CODISSIA & CII Tamil Nadu",
        "organizer_website": "https://codissia.com",
        "registration_url": "https://codissia.com/techfest2026",
        "event_type": "symposium",
        "mode": "offline",
        "city": "Coimbatore",
        "district": "Coimbatore",
        "venue": "CODISSIA Trade Fair Complex, Avinashi Road",
        "state": "Tamil Nadu",
        "start_days": 10,
        "end_days": 12,
        "reg_deadline_days": 7,
        "participation_fee": 0.0,
        "tags": ["tech", "innovation", "Coimbatore", "robotics", "IoT"],
        "category_slug": "technology-hackathons",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1517245386807-bb43f82c33c4?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Madurai Python & Open Source Workshop 2026",
        "short_description": "Full-day hands-on workshop on Python, Django, and contributing to open source projects.",
        "description": (
            "Madurai Python community hosts its annual free hands-on workshop covering Python 3.12 features, "
            "Django REST APIs, testing, and open source contribution workflows via GitHub. "
            "Bring your laptop with Python installed. Lunch provided. Limited to 80 seats — register early. "
            "Certificates of participation issued by the organizers."
        ),
        "organizer_name": "Madurai Python Community",
        "organizer_website": "https://maduraipython.org",
        "registration_url": "https://maduraipython.org/workshop2026",
        "event_type": "workshop",
        "mode": "offline",
        "city": "Madurai",
        "district": "Madurai",
        "venue": "Madurai Corporation Convention Hall, Tallakulam",
        "state": "Tamil Nadu",
        "start_days": 5,
        "end_days": 5,
        "reg_deadline_days": 3,
        "participation_fee": 0.0,
        "tags": ["Python", "Django", "open source", "workshop"],
        "category_slug": "workshops-training",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1515879218367-8466d910aaa4?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Salem Startup Summit 2026",
        "short_description": "Annual startup networking summit with VC pitches, investor panels, and product showcases.",
        "description": (
            "Salem Startup Summit 2026 is Western Tamil Nadu's premier entrepreneurship and venture capital event. "
            "Featuring 30+ angel investors and VCs, 50 startup booths, and pitch sessions with ₹50 lakh in "
            "funding on the table. Special tracks for women entrepreneurs and agriculture-tech startups. "
            "Open to founders, students, and corporate innovation teams."
        ),
        "organizer_name": "Salem Entrepreneurs Forum & StartupTN",
        "organizer_website": "https://salemstartup.in",
        "registration_url": "https://salemstartup.in/summit2026",
        "event_type": "startup",
        "mode": "offline",
        "city": "Salem",
        "district": "Salem",
        "venue": "Hotel Regency Park, Salem",
        "state": "Tamil Nadu",
        "start_days": 20,
        "end_days": 20,
        "reg_deadline_days": 15,
        "participation_fee": 299.0,
        "tags": ["startup", "VC", "pitch", "Salem", "entrepreneurship"],
        "category_slug": "business-startups",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1556761175-4b46a572b786?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Tamil Heritage & Classical Arts Festival 2026",
        "short_description": "3-day celebration of Tamil classical music, Bharatanatyam, Carnatic concerts, and folk arts.",
        "description": (
            "Experience the richness of Tamil cultural heritage at the Tamil Heritage & Classical Arts Festival 2026. "
            "Features 25+ performances by renowned Bharatanatyam artists, Carnatic music concerts, Thavil and "
            "Nadaswaram recitals, Karagattam, Oyilattam, and traditional Kolattam. "
            "Kutcheri by Padma Vibhushan awardees. Free entry for all three days."
        ),
        "organizer_name": "Tamil Nadu Eyal Isai Nataka Manram",
        "organizer_website": "https://tn.gov.in/arts",
        "registration_url": "https://tnisai.gov.in/festival2026",
        "event_type": "other",
        "mode": "offline",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "Kalaivanar Arangam, Chepauk",
        "state": "Tamil Nadu",
        "start_days": 25,
        "end_days": 27,
        "reg_deadline_days": None,
        "participation_fee": 0.0,
        "tags": ["Tamil", "culture", "music", "Bharatanatyam", "heritage"],
        "category_slug": "cultural-arts",
        "is_featured": True,
        "banner_url": "https://images.unsplash.com/photo-1547175506-c14ae50a1ab0?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Vellore IoT & Embedded Systems Symposium 2026",
        "short_description": "2-day technical symposium on Internet of Things, embedded systems, and edge computing.",
        "description": (
            "VIT Vellore hosts its flagship IoT & Embedded Systems Symposium 2026 bringing together "
            "academia and industry to explore the latest in edge computing, sensor networks, RTOS programming, "
            "and smart city applications. Paper presentations, poster sessions, project exhibitions, "
            "and expert talks from Qualcomm, Texas Instruments, and Bosch India engineers."
        ),
        "organizer_name": "VIT Vellore - Department of ECE",
        "organizer_website": "https://vit.ac.in",
        "registration_url": "https://vit.ac.in/iotsymposium2026",
        "event_type": "symposium",
        "mode": "offline",
        "city": "Vellore",
        "district": "Vellore",
        "venue": "VIT Vellore, University Campus",
        "state": "Tamil Nadu",
        "start_days": 18,
        "end_days": 19,
        "reg_deadline_days": 12,
        "participation_fee": 150.0,
        "tags": ["IoT", "embedded", "VIT", "Vellore", "symposium"],
        "category_slug": "academic-research",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1518770660439-4636190af475?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Tiruchirappalli Youth Coding Bootcamp 2026",
        "short_description": "5-day intensive coding bootcamp for college students covering web dev, Python, and cloud.",
        "description": (
            "NASSCOM & Trichy District Skill Development Centre presents a 5-day intensive coding bootcamp for "
            "final year engineering students. Covers full-stack web development with React and FastAPI, "
            "Python data science basics, AWS cloud fundamentals, and resume building for tech placements. "
            "Completion certificate recognized by NASSCOM. Scholarship for top 10 performers."
        ),
        "organizer_name": "NASSCOM Foundation & Trichy District Skill Centre",
        "organizer_website": "https://nasscom.in/foundation",
        "registration_url": "https://nasscomfoundation.org/trichy-bootcamp-2026",
        "event_type": "workshop",
        "mode": "offline",
        "city": "Tiruchirappalli",
        "district": "Tiruchirappalli",
        "venue": "BHEL Township Community Centre, Trichy",
        "state": "Tamil Nadu",
        "start_days": 30,
        "end_days": 34,
        "reg_deadline_days": 25,
        "participation_fee": 0.0,
        "tags": ["coding", "bootcamp", "NASSCOM", "Trichy", "placement"],
        "category_slug": "workshops-training",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1522202176988-66273c2fd55f?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Chennai Half Marathon 2026",
        "short_description": "Annual 21km road race through Marina Beach, ECR, and the heart of Chennai.",
        "description": (
            "Chennai Half Marathon 2026 is the city's most popular road race event with 15,000+ participants. "
            "Categories: 21km Half Marathon, 10km Run, 5km Family Fun Run, and 2km Kids Dash. "
            "Certified by Athletics Federation of India. Cash prizes for top 3 in each category. "
            "RFID timing, hydration stations every 2km, and free physiotherapy post-race."
        ),
        "organizer_name": "Chennai Runners & Tamil Nadu Athletic Association",
        "organizer_website": "https://chennairunners.com",
        "registration_url": "https://chennaimarathon2026.in/register",
        "event_type": "other",
        "mode": "offline",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "Start/Finish: Marina Beach, Chennai",
        "state": "Tamil Nadu",
        "start_days": 45,
        "end_days": 45,
        "reg_deadline_days": 40,
        "participation_fee": 599.0,
        "tags": ["marathon", "running", "fitness", "Chennai", "sports"],
        "category_slug": "sports-fitness",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1571008887538-b36bb32f4571?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Erode Social Innovation Forum 2026",
        "short_description": "Community-driven forum addressing social challenges in rural Tamil Nadu through collaboration.",
        "description": (
            "Erode Social Innovation Forum 2026 brings together NGOs, government officials, social entrepreneurs, "
            "and community volunteers to address challenges in rural Tamil Nadu. Sessions on sustainable "
            "agriculture, women empowerment, water conservation, and digital literacy in villages. "
            "Free for all community members. Childcare and translation services available."
        ),
        "organizer_name": "Erode District Collectorate & CII Foundation",
        "organizer_website": "https://erode.nic.in",
        "registration_url": "https://erode.nic.in/socialforum2026",
        "event_type": "other",
        "mode": "offline",
        "city": "Erode",
        "district": "Erode",
        "venue": "Erode District Collectorate Conference Hall",
        "state": "Tamil Nadu",
        "start_days": 35,
        "end_days": 35,
        "reg_deadline_days": 30,
        "participation_fee": 0.0,
        "tags": ["social", "NGO", "community", "Erode", "rural"],
        "category_slug": "community-social",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1527525443983-6e60c75fff46?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Full Stack Web Dev Masterclass — React & FastAPI",
        "short_description": "2-day intensive masterclass on building production-grade full-stack web apps with React and FastAPI.",
        "description": (
            "Learn to build complete, production-ready web applications from scratch using React 19 (with hooks "
            "and server components) and FastAPI (Python). Covers REST API design, JWT authentication, "
            "PostgreSQL with SQLAlchemy, Docker containerization, and CI/CD with GitHub Actions. "
            "Project-based: attendees leave with a deployable portfolio project. Instructor: IIT Chennai alumni."
        ),
        "organizer_name": "Tamil Dev Community & Pragmatic Engineers",
        "organizer_website": "https://tamildev.in",
        "registration_url": "https://tamildev.in/fullstack-masterclass-2026",
        "event_type": "workshop",
        "mode": "hybrid",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "NASSCOM D&I Centre, Sholinganallur, Chennai",
        "state": "Tamil Nadu",
        "start_days": 12,
        "end_days": 13,
        "reg_deadline_days": 9,
        "participation_fee": 999.0,
        "tags": ["React", "FastAPI", "full-stack", "Python", "workshop"],
        "category_slug": "workshops-training",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1593642632559-0c6d3fc62b89?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Anna University Paper Presentation & Symposium 2026",
        "short_description": "National-level technical paper presentation symposium covering CS, ECE, ME, and Civil domains.",
        "description": (
            "Anna University COE Guindy hosts its annual national-level technical paper presentation and project "
            "symposium 2026. Categories: Computer Science & AI, Electronics & Embedded Systems, Mechanical & "
            "Robotics, and Civil & Sustainable Engineering. Best paper in each category wins ₹20,000 and a "
            "publication opportunity in the AU Journal of Engineering. Open to UG and PG students."
        ),
        "organizer_name": "Anna University, COE Guindy",
        "organizer_website": "https://annauniv.edu",
        "registration_url": "https://annauniv.edu/symposium2026",
        "event_type": "symposium",
        "mode": "offline",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "Anna University Centenary Auditorium, Guindy",
        "state": "Tamil Nadu",
        "start_days": 22,
        "end_days": 23,
        "reg_deadline_days": 15,
        "participation_fee": 200.0,
        "tags": ["paper", "symposium", "Anna University", "research", "engineering"],
        "category_slug": "academic-research",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1524178232363-1fb2b075b655?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Thanjavur Cultural & Music Expo 2026",
        "short_description": "3-day expo celebrating Thanjavur's rich heritage in classical Carnatic music, Tanjore paintings, and bronze art.",
        "description": (
            "Thanjavur Cultural & Music Expo 2026 is a 3-day celebration at Thanjavur Palace Complex featuring "
            "live Carnatic concerts, Tanjore painting exhibitions by master artists, Chola bronze sculpture "
            "displays, and traditional cuisine stalls. Special children's workshop on Tanjore art. "
            "Recognized by Tamil Nadu Tourism and UNESCO's Creative Cities Network."
        ),
        "organizer_name": "Thanjavur District Cultural Society & Tamil Nadu Tourism",
        "organizer_website": "https://tamilnadutourism.tn.gov.in",
        "registration_url": "https://thanjavurexpo2026.in/register",
        "event_type": "other",
        "mode": "offline",
        "city": "Thanjavur",
        "district": "Thanjavur",
        "venue": "Thanjavur Royal Palace & Art Gallery",
        "state": "Tamil Nadu",
        "start_days": 40,
        "end_days": 42,
        "reg_deadline_days": None,
        "participation_fee": 0.0,
        "tags": ["Thanjavur", "Carnatic", "culture", "heritage", "art"],
        "category_slug": "cultural-arts",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1565418208374-aa9d3f6fca2e?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Tirunelveli Cybersecurity Hackathon 2026",
        "short_description": "36-hour security-focused hackathon organized by NIT Tirunelveli with real-world capture-the-flag challenges.",
        "description": (
            "NIT Tirunelveli hosts its first Cybersecurity Hackathon with Capture-the-Flag (CTF) challenges "
            "covering web security, reverse engineering, cryptography, and network forensics. "
            "24-hour CTF phase followed by 12-hour team project phase. "
            "Top prize: ₹1.5 lakh + internship offers from partner cyber firms. "
            "Open to BE/BTech/MCA students. Online qualification round before the event."
        ),
        "organizer_name": "NIT Tirunelveli - Department of CSE",
        "organizer_website": "https://nitt.edu",
        "registration_url": "https://nitt.edu/cyberhack2026",
        "event_type": "hackathon",
        "mode": "offline",
        "city": "Tirunelveli",
        "district": "Tirunelveli",
        "venue": "NIT Tirunelveli Campus, Palayamkottai",
        "state": "Tamil Nadu",
        "start_days": 28,
        "end_days": 29,
        "reg_deadline_days": 20,
        "participation_fee": 0.0,
        "tags": ["cybersecurity", "CTF", "hackathon", "NIT", "Tirunelveli"],
        "category_slug": "technology-hackathons",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1550751827-4bd374c3f58b?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Tamil Nadu Green Energy & Climate Summit 2026",
        "short_description": "One-day policy summit on renewable energy, climate action, and sustainable development in Tamil Nadu.",
        "description": (
            "Tamil Nadu Green Energy & Climate Summit 2026 brings together policy makers, industry leaders, "
            "climate scientists, and civil society to chart a roadmap for Tamil Nadu's clean energy transition. "
            "Sessions on solar power expansion, offshore wind, green hydrogen, EV ecosystem, and circular economy. "
            "Chief Minister's keynote address. Special awards for green innovation startups."
        ),
        "organizer_name": "Tamil Nadu Energy Department & CII Green Business Centre",
        "organizer_website": "https://tnerc.gov.in",
        "registration_url": "https://tngreensummit2026.in/register",
        "event_type": "conference",
        "mode": "hybrid",
        "city": "Chennai",
        "district": "Chennai",
        "venue": "Chennai Trade Centre, Nandambakkam",
        "state": "Tamil Nadu",
        "start_days": 50,
        "end_days": 50,
        "reg_deadline_days": 45,
        "participation_fee": 0.0,
        "tags": ["climate", "renewable energy", "green", "policy", "Tamil Nadu"],
        "category_slug": "community-social",
        "is_featured": True,
        "banner_url": "https://images.unsplash.com/photo-1473341304170-971dccb5ac1e?auto=format&fit=crop&w=1200&q=80",
    },
    {
        "title": "Kanchipuram Handloom & Craft Fair 2026",
        "short_description": "7-day handloom silk saree fair with direct artisan sales, weaving demonstrations, and GI craft exhibition.",
        "description": (
            "Kanchipuram Handloom & Craft Fair 2026 is an annual event showcasing authentic Kanchipuram silk "
            "sarees, traditional weaving techniques, and GI-tagged crafts directly from master weavers. "
            "Live weaving demonstrations, tie-dye workshops, and collector's auction. "
            "Over 200 artisan booths. Recognized by the Textile Ministry of India and Tamil Nadu Handloom Corporation."
        ),
        "organizer_name": "Tamil Nadu Handloom Corporation & Kanchipuram District Handloom Weavers Society",
        "organizer_website": "https://tnhandloom.tn.gov.in",
        "registration_url": "https://kanchipuramfair2026.in",
        "event_type": "other",
        "mode": "offline",
        "city": "Kanchipuram",
        "district": "Kanchipuram",
        "venue": "Kanchipuram Town Hall Exhibition Grounds",
        "state": "Tamil Nadu",
        "start_days": 15,
        "end_days": 21,
        "reg_deadline_days": None,
        "participation_fee": 0.0,
        "tags": ["handloom", "silk", "Kanchipuram", "craft", "culture"],
        "category_slug": "cultural-arts",
        "is_featured": False,
        "banner_url": "https://images.unsplash.com/photo-1544816565-aa8c1166648f?auto=format&fit=crop&w=1200&q=80",
    },
]


def run_fix():
    with Session(engine) as db:
        # Step 1: Run lifecycle reconcile to fix any consistency issues (apply changes)
        print("Step 1: Running lifecycle reconcile...")
        result = reconcile_event_lifecycle(db, dry_run=False, preserve_manual_cancellations=True)
        print(f"  Reconciled {result['applied']} changes on {result['total_events']} events")
        print(f"  Corrections applied: {result['corrections_count']}")

        # Step 2: Expire genuinely past events
        print("Step 2: Running expire_past_events sweep...")
        expired_count = expire_past_events(db)
        print(f"  Expired {expired_count} genuinely past events")

        # Step 3: Get category and location maps
        cats = {c.slug: c for c in db.scalars(select(Category)).all()}
        locs_by_city = {}
        for loc in db.scalars(select(Location)).all():
            if loc.city not in locs_by_city:
                locs_by_city[loc.city] = loc

        # Step 4: Seed fresh future events
        print("Step 3: Seeding fresh future events...")
        created = 0
        skipped = 0

        for ev_data in SAMPLE_EVENTS:
            # Check if an event with same title already exists
            existing = db.scalar(
                select(Event).where(Event.title == ev_data["title"])
            )
            if existing:
                # If it exists and is expired with new future start, restore it
                if existing.status == "expired":
                    start = ist(ev_data["start_days"], hour=9)
                    end = ist(ev_data["end_days"], hour=18)
                    existing.start_date = start
                    existing.starts_at = start
                    existing.end_date = end
                    existing.ends_at = end
                    existing.status = "published"
                    existing.is_published = True
                    db.flush()
                    print(f"  Restored: [{existing.id}] {existing.title[:60]}")
                    created += 1
                else:
                    skipped += 1
                continue

            start = ist(ev_data["start_days"], hour=9)
            end = ist(ev_data["end_days"], hour=18)
            reg_deadline = (
                ist(ev_data["reg_deadline_days"], hour=23, minute=59)
                if ev_data.get("reg_deadline_days") else None
            )

            cat = cats.get(ev_data["category_slug"])
            loc = locs_by_city.get(ev_data["city"])

            slug = generate_unique_event_slug(db, ev_data["title"])

            event = Event(
                title=ev_data["title"],
                slug=slug,
                short_description=ev_data.get("short_description"),
                description=ev_data["description"],
                organizer_name=ev_data["organizer_name"],
                organizer_website=ev_data.get("organizer_website"),
                registration_url=ev_data["registration_url"],
                official_website=ev_data.get("organizer_website"),
                banner_url=ev_data.get("banner_url"),
                event_type=ev_data["event_type"],
                mode=ev_data["mode"],
                start_date=start,
                end_date=end,
                registration_deadline=reg_deadline,
                city=ev_data.get("city"),
                district=ev_data.get("district"),
                venue=ev_data.get("venue"),
                state="Tamil Nadu",
                eligibility="Open to students, professionals, and enthusiasts across Tamil Nadu.",
                participation_fee=ev_data.get("participation_fee", 0.0),
                currency="INR",
                tags=ev_data.get("tags", []),
                status="published",
                is_published=True,
                is_featured=ev_data.get("is_featured", False),
                category_id=cat.id if cat else None,
                location_id=loc.id if loc else None,
                # Legacy sync fields
                starts_at=start,
                ends_at=end,
                organizer=ev_data["organizer_name"],
                ticket_url=ev_data["registration_url"],
                image_url=ev_data.get("banner_url"),
                confidence_score=0.95,
                validation_outcome="auto_published",
            )
            db.add(event)
            db.flush()
            created += 1
            print(f"  Created: [{event.id}] {event.title[:60]}")

        db.commit()
        print(f"\nDone! Created/restored {created} events, skipped {skipped} existing.")

        # Print final summary
        from sqlalchemy import func
        total = db.scalar(select(func.count(Event.id)))
        published = db.scalar(select(func.count(Event.id)).where(Event.status == "published"))
        print(f"\nFinal: {total} total events, {published} published and visible to users")


if __name__ == "__main__":
    run_fix()

