"""Demo data for local development. Safe to run more than once: existing rows are left alone."""

from app.core.security import hash_password
from app.db.session import Base, SessionLocal, engine
from app.models import (
    Assessment,
    Course,
    CourseMaterial,
    Department,
    Permission,
    Question,
    QuestionOption,
    Role,
    RolePermission,
    Site,
    User,
    UserRole,
)

PERMISSIONS = [
    ("*", "Full System Administrator access"),
    ("elearning:learn", "Take courses published for own division"),
    ("elearning:author", "Department admin: create and edit courses of own department"),
    ("elearning:manage_all", "E-learning administrator: manage courses of every department"),
    ("elearning:review", "View learner progress and reports"),
    ("elearning:assess", "Assessor: grade essay answers of learners in own division"),
    ("rbac:manage", "Manage users, passwords, dynamic roles & permissions"),
]

ROLES = {
    "ADMIN": ("System Administrator", ["*"]),
    "ELEARNING_ADMIN": ("E-Learning Administrator", ["elearning:manage_all", "elearning:review", "elearning:learn"]),
    "DEPT_ADMIN": ("Department Training Admin", ["elearning:author", "elearning:review", "elearning:learn"]),
    "ASSESSOR": ("Assessor", ["elearning:assess", "elearning:learn"]),
    "LEARNER": ("Learner", ["elearning:learn"]),
}

DEPARTMENTS = [("MEKANIK", "Mekanik & Workshop"), ("HSE", "HSE"), ("OPS", "Operations"), ("HRGA", "HRGA")]

USERS = [
    ("EMP-0001", "System Administrator", "admin@mining.co.id", None, ["ADMIN"]),
    ("EMP-0002", "E-Learning Admin", "elearning.admin@mining.co.id", "HRGA", ["ELEARNING_ADMIN"]),
    ("EMP-0003", "Training Admin Mekanik", "mekanik.admin@mining.co.id", "MEKANIK", ["DEPT_ADMIN"]),
    ("EMP-0004", "Training Admin HSE", "hse.admin@mining.co.id", "HSE", ["DEPT_ADMIN"]),
    ("EMP-0005", "Mechanic Learner", "mechanic@mining.co.id", "MEKANIK", ["LEARNER"]),
    ("EMP-0006", "Operator Learner", "employee@mining.co.id", "OPS", ["LEARNER"]),
    ("EMP-0007", "Mechanic Assessor", "assessor@mining.co.id", "MEKANIK", ["ASSESSOR"]),
]


def _question(db, assessment, position, text, qtype, options, points=1, explanation=""):
    q = Question(assessment_id=assessment.id, position=position, text=text, qtype=qtype,
                 points=points, explanation=explanation)
    db.add(q)
    db.flush()
    for i, (opt, correct) in enumerate(options):
        db.add(QuestionOption(question_id=q.id, position=i, text=opt, is_correct=correct))


def _ensure_assessor(db) -> None:
    """Idempotent: creates the assessor permission, role and demo user if they are missing."""
    perm = db.query(Permission).filter(Permission.code == "elearning:assess").first()
    if not perm:
        perm = Permission(code="elearning:assess", description=dict(PERMISSIONS)["elearning:assess"])
        db.add(perm)
        db.flush()
    role = db.query(Role).filter(Role.code == "ASSESSOR").first()
    if not role:
        role = Role(code="ASSESSOR", name="Assessor", description="Assessor", is_system=True)
        db.add(role)
        db.flush()
        for code in ("elearning:assess", "elearning:learn"):
            p = db.query(Permission).filter(Permission.code == code).one()
            db.add(RolePermission(role_id=role.id, permission_id=p.id))
    if not db.query(User).filter(User.email == "assessor@mining.co.id").first():
        site = db.query(Site).first()
        dept = db.query(Department).filter(Department.code == "MEKANIK").first()
        u = User(employee_code="EMP-0007", full_name="Mechanic Assessor", email="assessor@mining.co.id",
                 password_hash=hash_password("password123"), site_id=site.id if site else None,
                 department_id=dept.id if dept else None, is_active=True)
        db.add(u)
        db.flush()
        db.add(UserRole(user_id=u.id, role_id=role.id))


def run() -> None:
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        if db.query(Role).count():
            _ensure_assessor(db)  # add the assessor role to databases seeded before it existed
            db.commit()
            print("Seed skipped: data already exists.")
            return

        perms = {}
        for code, desc in PERMISSIONS:
            p = Permission(code=code, description=desc)
            db.add(p)
            perms[code] = p
        db.flush()

        roles = {}
        for code, (name, codes) in ROLES.items():
            r = Role(code=code, name=name, description=name, is_system=True)
            db.add(r)
            db.flush()
            for c in codes:
                db.add(RolePermission(role_id=r.id, permission_id=perms[c].id))
            roles[code] = r

        site = Site(code="SITE-01", name="Site Utama", region="Kalimantan")
        db.add(site)
        db.flush()

        depts = {}
        for code, name in DEPARTMENTS:
            d = Department(code=code, name=name)
            db.add(d)
            depts[code] = d
        db.flush()

        for code, name, email, dept, role_codes in USERS:
            u = User(employee_code=code, full_name=name, email=email,
                     password_hash=hash_password("password123"), site_id=site.id,
                     department_id=depts[dept].id if dept else None, is_active=True)
            db.add(u)
            db.flush()
            for rc in role_codes:
                db.add(UserRole(user_id=u.id, role_id=roles[rc].id))

        mek = depts["MEKANIK"]
        course = Course(
            title="Dasar Sistem Hidrolik Alat Berat", category="Mekanik", department_id=mek.id,
            description="Prinsip kerja hidrolik, pemeriksaan harian, dan tindakan saat tekanan tidak normal.",
            status="PUBLISHED", layout="sequential", show_answers="after_pass", pass_score=70,
            weight_pre=0, weight_post=40, weight_assessment=60, require_materials=True, created_by="Seed",
        )
        db.add(course)
        db.flush()
        db.add(CourseMaterial(course_id=course.id, position=0, kind="text", title="Prinsip tekanan fluida",
                              body="Tekanan di dalam sistem hidrolik diteruskan merata ke seluruh fluida. "
                                   "Gaya kecil di piston kecil menghasilkan gaya besar di piston besar."))
        db.add(CourseMaterial(course_id=course.id, position=1, kind="text", title="Pemeriksaan harian",
                              body="Periksa level oli, kebocoran selang, dan suhu oli sebelum unit dioperasikan."))
        pre = Assessment(course_id=course.id, position=0, kind="pre_test", title="Pre-test: Hidrolik",
                         description="Ukur pengetahuan awal Anda. Nilai ini tidak mempengaruhi kelulusan.",
                         max_attempts=1)
        post = Assessment(course_id=course.id, position=1, kind="post_test", title="Post-test: Hidrolik",
                          description="Dibuka setelah semua materi selesai.", max_attempts=3)
        quiz = Assessment(course_id=course.id, position=2, kind="assessment", title="Assessment Akhir",
                          description="Penilaian akhir dengan batas waktu.", max_attempts=3, time_limit_minutes=15,
                          shuffle_questions=True, pass_score=75)
        for a in (pre, post, quiz):
            db.add(a)
        db.flush()
        _question(db, pre, 0, "Komponen apa yang mengubah energi hidrolik menjadi gerak lurus?", "single",
                  [("Pompa", False), ("Silinder hidrolik", True), ("Filter", False)])
        _question(db, post, 0, "Pemeriksaan harian yang wajib dilakukan sebelum unit beroperasi?", "single",
                  [("Level oli dan kebocoran", True), ("Warna cat unit", False)], explanation="Cek oli dan selang.")
        _question(db, post, 1, "Hukum yang menjelaskan tekanan fluida diteruskan merata?", "true_false",
                  [("Benar", True), ("Salah", False)], explanation="Hukum Pascal.")
        _question(db, post, 2, "Pilih dua hal yang menandakan kebocoran hidrolik.", "multiple",
                  [("Oli menetes di bawah unit", True), ("Tekanan naik stabil", False), ("Selang lembap", True)],
                  points=2)
        _question(db, quiz, 0, "Tindakan pertama saat tekanan hidrolik turun tiba-tiba?", "single",
                  [("Hentikan unit dan laporkan", True), ("Tambah throttle", False)], points=2)
        _question(db, quiz, 1, "Suhu oli yang terlalu tinggi dapat menyebabkan?", "single",
                  [("Oli cepat rusak dan viskositas turun", True), ("Oli menjadi lebih kental", False)], points=2)

        hse = depts["HSE"]
        induksi = Course(
            title="Induksi K3 Dasar Tambang", category="HSE", department_id=hse.id,
            description="Aturan keselamatan dasar sebelum bekerja di area tambang.",
            status="PUBLISHED", layout="sequential", show_answers="after_attempt", pass_score=75,
            weight_pre=0, weight_post=0, weight_assessment=100, require_materials=True, created_by="Seed",
        )
        db.add(induksi)
        db.flush()
        db.add(CourseMaterial(course_id=induksi.id, position=0, kind="text", title="Alat pelindung diri",
                              body="Helm, sepatu safety, rompi, dan kacamata wajib dikenakan di area produksi."))
        db.add(CourseMaterial(course_id=induksi.id, position=1, kind="link", title="Prosedur K3 (contoh tautan)",
                              body="https://www.ilo.org/topics/safety-and-health-work", required=False))
        check = Assessment(course_id=induksi.id, position=0, kind="assessment", title="Ujian Induksi K3",
                           max_attempts=0, time_limit_minutes=10)
        db.add(check)
        db.flush()
        _question(db, check, 0, "Apa yang wajib dipakai di area produksi?", "single",
                  [("Helm dan sepatu safety", True), ("Sandal jepit", False)], explanation="APD minimum.")
        _question(db, check, 1, "Area yang aman untuk parkir unit?", "single",
                  [("Area yang ditentukan", True), ("Jalur angkut", False)])

        general = Course(
            title="Pengenalan Platform & Cara Belajar", category="Umum", department_id=None,
            description="Panduan singkat untuk semua karyawan. Terbuka untuk semua divisi.",
            status="PUBLISHED", layout="free", show_answers="never", pass_score=0,
            weight_pre=0, weight_post=0, weight_assessment=0, require_materials=True, created_by="Seed",
        )
        db.add(general)
        db.flush()
        db.add(CourseMaterial(course_id=general.id, position=0, kind="text", title="Selamat datang",
                              body="Pilih kursus dari daftar, selesaikan materi, lalu kerjakan penilaian."))

        db.commit()
        print("Seed complete. Demo password: password123")
    finally:
        db.close()


if __name__ == "__main__":
    run()
