# ممیزی آمادگی ادغام مخزن `nexus-ai-agent`

**تاریخ ممیزی:** 2026-12-10  
**مخزن:** [loopyy1x-sudo/nexus-ai-agent](https://github.com/loopyy1x-sudo/nexus-ai-agent)  
**نقطهٔ بررسی:** `main` در commit `e2018ab2a41ca7be1e8db719bfe40e73daab61ba`  
**روش:** read-only؛ هیچ push، merge، حذف branch یا تغییر تنظیمات GitHub انجام نشد.

## تصمیم اجرایی

تمام branchها نباید وارد `main` شوند. مخزن اکنون ۳۴۰ branch واقعی دارد. ۱۴۵ tip branch در تاریخچهٔ `main` قرار گرفته‌اند و ۱۹۵ branch هنوز ادغام نشده‌اند. از ۲۶۱ branch با پیشوند `arena/`، تعداد ۱۰۵ branch قبلاً در `main` قابل مشاهده است و ۱۵۶ branch باقی‌مانده هیچ PR باز مرتبطی ندارند.

در وضعیت فعلی هیچ‌یک از سه PR باز مجوز ادغام ندارد:

- [PR #5](https://github.com/loopyy1x-sudo/nexus-ai-agent/pull/5) با وضعیت `CONFLICTING` است و ۱۴ commit، ۱۸ فایل و ۹۵۲ خط افزوده دارد.
- [PR #8](https://github.com/loopyy1x-sudo/nexus-ai-agent/pull/8) با وضعیت `CONFLICTING` است و ۳ commit، ۶ فایل و ۴۵۲ خط افزوده دارد.
- [PR #7](https://github.com/loopyy1x-sudo/nexus-ai-agent/pull/7) draft، عقب‌افتاده از `main` و دارای checkهای failed است.

[PR #4](https://github.com/loopyy1x-sudo/nexus-ai-agent/pull/4) قبلاً با موفقیت ادغام شده و اکنون بخشی از تاریخچهٔ `main` است. [PR #6](https://github.com/loopyy1x-sudo/nexus-ai-agent/pull/6) نیز پس از آن ادغام شده است. بنابراین تصمیم درست دربارهٔ #4، حفظ آن و انجام post-merge verification است؛ بازادغام یا cherry-pick دوبارهٔ آن ممنوع است.

## وضعیت Git و branch inventory

| شاخص | مقدار | نتیجه |
|---|---:|---|
| `main` tip | `e2018ab2a41c` | نقطهٔ مرجع فعلی |
| branch واقعی | 340 | حجم زیاد و نیازمند پالایش |
| branch با tip موجود در `main` | 145 | merge یا معادل آن قبلاً انجام شده |
| branch ادغام‌نشده | 195 | هیچ‌کدام خودکار merge نشود |
| branchهای `arena/*` | 261 | 156 مورد هنوز ادغام‌نشده‌اند |
| tag | 9 | قبل از هر پاک‌سازی backup شوند |
| PRهای ثبت‌شده | 8 | 5 ادغام‌شده، 3 باز |
| ref مصنوعی pull در mirror | 20 | branch محصولی محسوب نشود |
| `git fsck --full --strict` | موفق | object corruption مشاهده نشد |

فهرست کامل branchها، tip commit، تاریخ commit، author، فاصله از `main`، تعداد فایل‌های diff و ارتباط با PR در فایل machine-readable ضمیمه شده است: [branch-inventory.csv](./branch-inventory-2026-12-10.csv) و [branch-inventory.json](./branch-inventory-2026-12-10.json).

هشدار مهم: در inventory برای چند branch قدیمی، Git پیام `multiple merge bases` داده است. این branchها سابقهٔ چندشاخه‌ای دارند و مقایسهٔ سادهٔ `main...branch` برای تصمیم محصولی کافی نیست. این مورد دلیل دیگری برای merge نکردن wildcard یا ادغام گروهی branchهای قدیمی است.

### طبقه‌بندی تصمیمی branchها

| طبقه | نمونه | تصمیم |
|---|---|---|
| `MERGED_HISTORY` | `feat/task-155-packs-doctor`، `openhands/nagar-truth-reconciliation-20261208`، `arena/5f2fcc0b-nexus-ai-agent` | ادغام دوباره ممنوع؛ فقط archive پس از backup |
| `OPEN_REPAIR_REQUIRED` | `arena/f52c14c9-nexus-ai-agent`، `recovery/w1-claim-lease-fencing` | از main جدید branch بازسازی شود؛ PR فعلی مستقیم merge نشود |
| `DRAFT_OR_STALE` | `openhands/agents-md-2026-W50` | یا rebase و آماده‌سازی مجدد، یا بستن PR و نگهداری branch به‌عنوان archive |
| `ARENA_ARTIFACT` | ۱۵۶ branch ادغام‌نشدهٔ `arena/*` | merge نشود؛ فقط اگر claim محصولی مشخص دارد، با PR تازه و scope محدود بازسازی شود |
| `NO_PR_STALE` | branchهای قدیمی `jules/*`، `trae/*`، `safe-campaign-worktree` و مشابه | close/archive پس از export و بررسی مالکیت |
| `SECURITY_HOLD` | هر branch دارای secret unresolved یا evidence غیرقابل‌ردیابی | تا رفع finding و چرخش secret ادغام نشود |
| `CONFLICTING` | PR #5 و PR #8 | حل conflict روی branch تازه از `main`؛ انتخاب کورکورانهٔ ours/theirs ممنوع |

این طبقه‌بندی، حکم حذف فوری branch نیست. ابتدا refها، tagها و commitهای ارزشمند export شوند. سپس owner هر branch باید تصمیم `merge`, `rebuild`, `archive` یا `close` را ثبت کند.

## وضعیت PRها

| PR | branch | وضعیت | فاصله از `main` | تغییرات | تصمیم |
|---:|---|---|---:|---:|---|
| #1 | `feat/task-155-packs-doctor` | merged | در تاریخچه | — | حفظ تاریخچه |
| #2 | `feat/l4-cert-diagnostics-20261207` | merged | در تاریخچه | — | حفظ تاریخچه |
| #3 | `openhands/l4-closeout-board-20261207` | merged | در تاریخچه | — | حفظ تاریخچه |
| #4 | `openhands/nagar-truth-reconciliation-20261208` | merged | در تاریخچهٔ `main` | — | دوباره merge نشود؛ post-merge verification |
| #5 | `arena/f52c14c9-nexus-ai-agent` | open, `CONFLICTING` | 14 ahead / 18 behind | 18 فایل، +952 / -27 | بازسازی از `main` و انتخاب commitهای معتبر |
| #6 | `arena/5f2fcc0b-nexus-ai-agent` | merged | tip در `main` | — | حفظ تاریخچه |
| #7 | `openhands/agents-md-2026-W50` | open draft, `BEHIND` | 1 ahead / 18 behind | 1 فایل، +40 / -54 | rebase و review یا close |
| #8 | `recovery/w1-claim-lease-fencing` | open, `CONFLICTING` | 3 ahead / 18 behind | 6 فایل، +452 / -2 | استخراج بخش مستنداتی معتبر در PR تازه |

### PR #5

این PR هم‌زمان بخش‌هایی از `docs/README.md`، evidenceهای benchmark، `src/nexus_ai_agent/execution/staging.py`، creative spine، filesystem policy و تست‌های staging را تغییر می‌دهد. با PR #8 در دو فایل overlap دارد: `docs/README.md` و `docs/audits/benchmarks/wave9_real_media_slice_750f9b9f199e.json`.

روش درست این است که از tip فعلی `main` یک integration branch موقت ساخته شود. سپس commitهای PR #5 به‌صورت تک‌به‌تک یا با cherry-pick انتخابی وارد شوند. هر commit باید با تست تغییر‌یافته و بررسی evidence همراه باشد. commitهایی که فقط خروجی benchmark یا تکرار evidence تولید می‌کنند، بدون بررسی provenance و SHA-bound بودن وارد نشوند.

### PR #8

عنوان PR دربارهٔ recovery و claim lease است، اما بخشی از متن آن صراحتاً می‌گوید Wave 1 با attempt-lease موجود در `main` superseded شده است. بنابراین merge کامل آن می‌تواند مستندات قدیمی یا متناقض را وارد شاخهٔ اصلی کند. فقط بخش‌هایی که هنوز با کد و قرارداد فعلی منطبق‌اند، در یک PR جدید و کوچک‌تر نگهداری شوند.

### PR #7

تغییر `AGENTS.md` به‌خودی‌خود کم‌ریسک‌تر از کد runtime است، اما PR draft و ۱۸ commit عقب‌تر است و چهار check failed دارد. ابتدا باید از `main` فعلی rebase شود. تغییرات دستورالعملی باید با ساختار واقعی repository، سیاست secret و workflowهای جاری تطبیق داده شوند. تا آن زمان merge نشود.

## وضعیت CI و branch protection

در tree فعلی `main` پنج workflow وجود دارد:

- `.github/workflows/ci.yml`
- `.github/workflows/queue-ownership-mutations.yml`
- `.github/workflows/maintenance.yml`
- `.github/workflows/nagar-durable-backup.yml`
- `.github/workflows/langsmith-smoke.yml`

`ci.yml` jobهای سنگینی مانند lint، تست non-slow، extras matrix، Python parity، continuum evidence، mutation campaignهای متعدد، migration PostgreSQL، dependency audit و merge-base guard دارد. با این حال branch protection فعلی فقط سه context را required کرده است:

- `lint (ruff + mypy + version lockstep)`
- `merge-base-guard (base == main)`
- `test (pytest -m "not slow")`

این یعنی سبز شدن سه check، به‌تنهایی موفقیت mutation، provenance، dependency audit، parity یا security workflowها را تضمین نمی‌کند. در زمان ممیزی، آخرین run مربوط به `main` روی commit `e2018ab2a41c` در وضعیت `queued` بود. آخرین CI کامل شناخته‌شده روی parent قبلی `4c7980cf5928` موفق بود.

### سیاست پیشنهادی CI

به‌جای required کردن دستی ده‌ها job matrix که نگهداری آن دشوار است، یک job aggregator با نام ثابت مانند `merge-gate` ساخته شود. این job باید به همهٔ gateهای لازم `needs:` داشته باشد و فقط در صورت موفقیت آن‌ها موفق شود. سپس فقط این checkها در branch protection required شوند:

1. `merge-base-guard`
2. `lint`
3. `test`
4. `merge-gate`

`merge-gate` باید صریحاً نتیجهٔ این دسته‌ها را بررسی کند:

- static quality: Ruff، mypy، deptry و version lockstep؛
- changed-file و integration tests؛
- full non-slow suite؛
- dependency audit و lockfile review؛
- extras matrix و Python parity؛
- mutation evidence با تعداد mutant، killed count، survivor count و SHA؛
- provenance/evidence validation؛
- security workflows و secret scan؛
- migration و smoke checks برای اجزای فعال.

Jobی که `continue-on-error` دارد، artifact ناقص تولید می‌کند، روی SHA دیگری اجرا شده یا فقط annotation تولید می‌کند، نباید به‌عنوان gate موفق پذیرفته شود.

## یافتهٔ امنیتی

Gitleaks نسخهٔ `8.30.1` روی mirror کامل اجرا شد. نتیجه:

- ۲٬۸۰۲ commit اسکن شد.
- حدود ۷۹٫۷۵ مگابایت داده بررسی شد.
- ۹۲ finding گزارش شد.
- همهٔ findingها از rule `generic-api-key` بودند.
- الگوی غالب در تست‌ها، فایل‌های evidence با نام `red` و fixtureها دیده شد.
- ۷۲ finding در تاریخچهٔ قابل‌دسترسی `main` قرار دارند و ۷۱ مورد به pathهایی مربوط‌اند که در tree فعلی `main` هم وجود دارند.

این نتیجه ثابت نمی‌کند که secret واقعی وجود دارد و ثابت نمی‌کند که همهٔ موارد بی‌خطرند. قبل از merge هر branch جدید، هر ۹۲ finding باید با یکی از این dispositionها ثبت شود:

- `TEST_FIXTURE`: مقدار غیرواقعی و محدود به fixture؛
- `REDACTED_EVIDENCE`: خروجی redacted بدون credential قابل‌استفاده؛
- `FALSE_POSITIVE`: با دلیل قابل تکرار؛
- `REAL_SECRET_REVOKED`: secret واقعی که revoke و rotate شده؛
- `UNRESOLVED`: مانع merge.

فایل redacted اسکن در [gitleaks.json](./gitleaks-redacted-2026-12-10.json) نگهداری شده است. مقدار secret در گزارش ذخیره نشده است. تا ثبت disposition برای همهٔ موارد، وضعیت امنیتی repository باید `SECURITY_HOLD` باقی بماند.

## برنامهٔ ادغام پیشنهادی

### مرحلهٔ صفر: تثبیت و backup

1. از همهٔ remote branchها، tagها و PR headها bundle و mirror backup تهیه شود.
2. SHA-256 فایل‌های backup ثبت شود.
3. فهرست owner و claim هر branch در ledger نگهداری شود.
4. تا پایان این مرحله هیچ branch حذف و هیچ force push انجام نشود.

### مرحلهٔ یک: security gate

1. Gitleaks و در صورت امکان TruffleHog روی کل تاریخچه و تمام refها اجرا شوند.
2. هر finding disposition مشخص داشته باشد.
3. secret واقعی revoke و rotate شود.
4. `.env`، private key، certificate و credential وارد tree یا artifact عمومی نشود.
5. evidenceهای redacted از evidenceهای دارای مقدار حساس جدا شوند.

### مرحلهٔ دو: branch and ancestry gate

1. فقط branch دارای owner، هدف محصولی، issue/claim و scope روشن candidate شود.
2. branchهایی که tip آن‌ها در `main` است، دوباره merge نشوند.
3. branchهای قدیمی ابتدا روی `main` فعلی rebase یا با PR جدید بازسازی شوند.
4. branchهایی با merge-baseهای متعدد، قبل از هر merge manual review شوند.
5. branchهای `arena/*` به‌صورت batch یا wildcard انتخاب نشوند.

### مرحلهٔ سه: ساخت candidate PRهای کوچک

1. از `main` فعلی integration branch ساخته شود.
2. از PR #5 فقط تغییرات runtime و تست‌های قابل اثبات استخراج شوند.
3. از PR #8 فقط مستندات و evidenceهای هنوز معتبر استخراج شوند.
4. PR #7 پس از rebase و review مستقل تصمیم‌گیری شود.
5. هر candidate یک موضوع، یک owner، یک معیار پذیرش و یک rollback واضح داشته باشد.

### مرحلهٔ چهار: verification

ترتیب اجرای تست برای هر candidate:

1. changed-file tests به‌صورت serial؛
2. unit و architecture tests مربوط به همان مرز؛
3. integration tests و media/FFmpeg tests در محیط دارای dependency؛
4. full non-slow suite؛
5. extras matrix و Python parity؛
6. mutation و provenance evidence؛
7. full required CI روی همان commit نهایی؛
8. مرور انسانی diff، dependency، migration و security.

سبز شدن تست به دلیل skip، کاهش assertion، حذف fixture، پنهان کردن failure یا تغییر required check معتبر نیست.

### مرحلهٔ پنج: merge train

1. یک PR در هر نوبت merge شود.
2. بعد از هر merge، `main` دوباره checkout و smoke شود.
3. candidate بعدی حتماً روی `main` تازه rebase شود.
4. قبل از merge، required checkها باید روی آخرین SHA سبز و complete باشند.
5. پس از هر merge tag بازگشت مانند `pre-merge-train-YYYYMMDD-HHMM` و tag موفقیت همان مرحله ساخته شود.
6. در صورت افت تست یا رفتار runtime، قطار متوقف شود.

## کارهایی که نباید انجام شوند

- merge همهٔ branchها با wildcard یا اسکریپت بدون allow-list؛
- merge هر branch صرفاً به‌دلیل وجود آن در GitHub؛
- force push روی `main` یا branchهای دارای تاریخچهٔ ارزشمند؛
- squash کردن تاریخچه بدون تصمیم صریح مالک و ثبت اثر آن؛
- حذف branch پیش از backup و ثبت SHA؛
- merge PR با checkهای `queued`، `in_progress`، `cancelled`، `failed` یا `skipped`؛
- اعتماد به سبز بودن mutation بدون بررسی تعداد mutant و evidence متصل به SHA؛
- کاهش required checks برای سبز کردن PR؛
- skip کردن full non-slow suite برای کوتاه کردن زمان؛
- حل conflict با انتخاب کورکورانهٔ `ours` یا `theirs`؛
- انتقال `.env`، token، private key، certificate یا secret به `main`؛
- ادغام branchهای `arena/*` به‌دلیل تعداد زیاد یا نام‌گذاری آن‌ها؛
- ادغام evidenceای که SHA، commit، environment یا producer آن قابل ردیابی نیست؛
- بازادغام PR #4 یا cherry-pick کردن commitهایی که همین حالا در `main` هستند.

## rollback plan

برای هر merge، parent commit و merge commit در ledger ثبت شود. پیش از شروع قطار، `main` با SHA فعلی `e2018ab2a41ca7be1e8db719bfe40e73daab61ba` tag یا bundle شود. اگر candidate بعدی مشکل ایجاد کرد:

1. merge قطار متوقف شود؛
2. artifactها و logهای همان SHA حفظ شوند؛
3. اگر merge commit مستقل است، با revert همان merge commit بازگردانده شود؛
4. اگر چند commit متوالی به رفتار مشترک منجر شده‌اند، revert گروهی با review دو نفره انجام شود؛
5. reset یا force push روی `main` انجام نشود؛
6. پس از rollback، smoke، required CI و migration status دوباره بررسی شوند.

## post-merge verification

بعد از هر merge این موارد باید ثبت شوند:

- `git fsck --full --strict`؛
- clean working tree و diff check؛
- lint، format و type check؛
- changed-file tests و full non-slow؛
- وضعیت FFmpeg، database و integration dependencies؛
- provenance/evidence digest متصل به SHA جدید؛
- mutation campaign بدون survivor غیرموجه؛
- secret scan incremental و full history در release gate؛
- health check سرویس‌ها و migration؛
- لینک CI run و artifactهای immutable؛
- تصمیم owner برای branch source: نگهداری، archive یا close.

## تصمیم نهایی

`main` در وضعیت قابل استفاده است، اما برای پذیرش کارهای بعدی باید merge train کنترل‌شده داشته باشد. PR #4 و #6 بخشی از تاریخچهٔ معتبر `main` هستند و ادغام مجدد نمی‌خواهند. PR #5 و #8 فعلاً باید از merge خارج شوند و به دو PR تازه، کوچک و مبتنی بر `main` فعلی تبدیل شوند. PR #7 تا rebase، رفع failureها و خارج شدن از حالت draft merge نشود. ۱۵۶ branch ادغام‌نشدهٔ `arena/*` و سایر branchهای بدون PR باید archive/candidate-review شوند، نه اینکه مستقیم وارد `main` شوند.

تا تعیین تکلیف ۹۲ finding Gitleaks و تکمیل `merge-gate`، وضعیت نهایی پروژه برای ادغام گسترده `NOT READY FOR BULK MERGE` است.

## وضعیت یکپارچه‌سازی پس از ممیزی (2026-12-10)

این بخش توصیهٔ بالا را با نتیجهٔ واقعی یکپارچه‌سازی به‌روز می‌کند؛ خود ممیزی به‌عنوان سند تاریخی دست‌نخورده می‌ماند.

- **PR #5:** `main` در آن merge شد؛ تعارض `docs/README.md` و دو artifact با نگه‌داشتن زنجیرهٔ معتبر `main` حل شد، artifact کهنهٔ `4c70c470` حذف شد و یک اجرای تازهٔ N=3 روی head ادغام‌شده ثبت شد. گیت Wave 9 روی همان head سبز است.
- **PR #8:** تغییر یکتای آن (گارد چرخه در `_reaches_head_bound_evidence`) در PR #5 وارد شد؛ باقی آن رکورد برنامهٔ بازیابی و یک مسیر `EVIDENCE_ONLY_PATHS` است و artifact کهنهٔ `297aca38` حذف می‌شود.
- **PR #7:** `AGENTS.md` با واقعیت فعلی (گیت Wave 9 و `merge-gate`) به‌روز شد و پس از rebase وارد می‌شود.
- **`merge-gate`:** کد آن پیاده‌سازی و به `pull_request` محدود شد. required کردن آن در branch protection اقدام owner است؛ توکن integration اجازهٔ خواندن یا نوشتن protection را ندارد (403).
- **Gitleaks:** ۹۲ finding در [GITLEAKS_DISPOSITION_2026-12-10.md](GITLEAKS_DISPOSITION_2026-12-10.md) تعیین تکلیف شد؛ هیچ credential زنده‌ای نشان داده نشد.
