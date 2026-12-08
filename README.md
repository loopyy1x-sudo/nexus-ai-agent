NEXUS AI Agent

> **Version: v3.13.0**

A local-first creative execution platform. Built around inspectable workflows, controlled media execution, and evidence-based verification.

NEXUS AI Agent is an evolving Python platform for turning creative intent into executable workflows and verifiable digital artifacts.

Its central product direction is NAGAR One: a local-first creative studio built on a reusable execution engine rather than a collection of disconnected bot commands.

Telegram is one adapter over the platform, not the product boundary. The same architectural direction supports HTTP/API access, the Studio workbench, and specialized execution and verification lanes.

The project prioritizes explicit state transitions, bounded execution, artifact integrity, reproducible evidence, and honest capability reporting.

«Current status: NOT READY for production certification.
L4 production-grade certification has not been achieved. Implemented modules, passing tests, and successful CI runs must not be interpreted as proof of end-to-end production readiness.»

---

1. Product Vision

The intended creative execution lifecycle is:

Creative Intent
      |
      v
Capability Resolution
      |
      v
Execution Planning
      |
      v
Compiled Execution Graph
      |
      v
Queue & Controlled Execution
      |
      v
Staged Artifact Publication
      |
      v
Independent Artifact Verification
      |
      v
Provenance & Revision Binding
      |
      v
Accepted Artifact / Revision

This is the target architectural lifecycle. Not every stage is yet certified as a complete production path.

The system is designed to distinguish:

- A request from an approved execution plan.
- A planned operation from an executed operation.
- A generated file from a verified artifact.
- An artifact from an accepted revision.
- A test result from independent certification.
- An implemented component from a fully integrated production capability.

Deterministic behavior is expected from controlled, parameterized operations. Generative AI and external providers may produce variable outputs and are not inherently deterministic.

2. Platform Surfaces

NEXUS is organized around a shared engine with multiple potential entry points.

Core Execution Engine

The core contains the domain models, capability definitions, planning and execution components, queue infrastructure, media operations, and verification primitives.

The intended architecture keeps product behavior out of individual adapters wherever practical.

NAGAR One Studio

NAGAR One is the local-first creative studio direction.

Its goal is to let a user create a project, manage revisions and assets, execute media workflows, inspect results, and accept verified outputs without requiring a permanently hosted cloud service.

Local media execution depends on the availability of the required system tools, including FFmpeg and FFprobe.

Telegram Adapter

Telegram provides a messaging-based interface to selected platform and community features.

It is an adapter, not the canonical definition of the creative engine. A command being registered in Telegram does not automatically establish that the complete Studio workflow is available or certified.

HTTP / API Surface

HTTP endpoints provide an additional integration boundary for dashboard, Studio, and application workflows.

API availability, authentication, supported operations, and production status must be evaluated from the actual runtime configuration and capability registry.

Specialized Execution and Verification Lanes

The repository also contains specialized workstreams, including IBPC and real-media execution experiments.

These lanes provide implementation and verification evidence. Their existence does not independently establish production certification.

---

3. Current Verification Status

The repository maintains a machine-readable operation truth projection:

"OPERATION_TRUTH.json"

This projection distinguishes registered capabilities and their maturity levels. It is a more authoritative status reference than a manually maintained feature list.

Repository audit snapshot — 2026-12-08

Measurement| Verified status
Operation records| 114
L0| 20
L1| 82
L3| 12
L4| 0
Catalog operations absent from runtime registry| 20
Production-grade certification| Not achieved

The maturity counts describe the recorded operation projection. They do not mean that every operation is a complete, user-accessible, production-ready feature.

Certification Policy

NEXUS does not claim L4 certification merely because:

- Unit tests pass.
- CI checks are green.
- A component has an implementation.
- A benchmark completes.
- An integration test uses a real database.
- An isolated verification harness succeeds.

L4 requires independently measurable, production-like evidence and the required independent Prober and Conductor reviews.

Until those requirements pass, the project remains NOT READY for production certification.

---

4. Real-Media Evidence

The current real-media benchmark is deliberately narrow.

The verified fixture uses:

- 12 video frames.
- 96 × 64 frame dimensions.
- 24 frames per second.
- A short stereo audio input at 48 kHz.
- A local execution and verification workflow.

The benchmark measures a constrained media-processing path. It does not establish performance for full-resolution video, long-form editing, complex compositions, or production workloads.

Portrait and scene operations in the current benchmark include synthetic components. Their timings must not be presented as real inference performance.

The benchmark uses three measured trials after a warm-up. With N=3, the reported maximum must not be interpreted as a statistically reliable production p95 latency.

All performance claims must identify their fixture, environment, sample count, and limitations.

---

5. Engineering Principles

Evidence Before Claims

Every important capability should have a traceable relationship between:

1. Its declared contract.
2. Its implementation.
3. Its runtime registration.
4. Its tests.
5. Its integration path.
6. Its operational evidence.

A source file alone is not proof that a product capability is reachable.

Explicit Revision Lifecycle

Projects and revisions should have explicit identities and state transitions.

An artifact must not silently replace an accepted revision. Publication, verification, acceptance, and rejection are separate operations.

Safe Execution

Execution paths should enforce:

- Queue ownership and attempt fencing.
- Safe staging and controlled publication.
- Atomic writes where required.
- Path and workspace boundaries.
- Explicit authorization and consent.
- Failure isolation and cleanup.
- Protection against stale workers publishing obsolete results.

Provenance and Integrity

The architecture is intended to provide verifiable relationships between execution requests, revisions, input assets, rendered outputs, and provenance records.

A signed passport, a content digest, and a Merkle-based integrity structure are separate mechanisms. Their existence as individual components must not be presented as proof that every production artifact is already connected to a complete, independently verified provenance chain.

Local-First, Optional Cloud

The platform should support local execution wherever practical.

External model providers, cloud storage, and hosted services are optional integrations. Their availability, quotas, terms, and pricing may change. Some operations require credentials and may incur charges.

No external provider is assumed to be permanently free or universally available.

---

6. Known Gaps

The following areas require additional integration or independent evidence before the platform can claim complete production readiness:

- Complete production wiring between passport creation, pinned revisions, AssetVersion ancestry, and accepted artifacts.
- Normal runtime scheduling and execution of the provenance outbox reconciliation path.
- Production integration of the creative graph unification path with the actual planning and execution workflow.
- Durable and auditable quarantine-retention decisions in the normal render-publication path.
- Full end-to-end verification of the creative workflow across its supported user-facing surfaces.
- Independent Prober and Conductor review for the required certification level.

These are engineering closure requirements, not documentation-only tasks.

The implementation status of each item should be tracked in the project board and evidence records.

---

7. Development and Testing

The project uses Python and an asynchronous execution architecture.

The repository includes automated tests, static checks, and specialized integration and reliability tests.

Common development checks:

make test
make lint
make types

The precise scope and result of each check must be taken from the current Makefile and CI workflow definitions.

For media workflows, install FFmpeg and FFprobe and verify their availability in the execution environment.

Never treat a successful subset of tests as equivalent to a complete release or certification gate.

---

8. Repository Documentation

The documentation hierarchy is intended to separate architecture, operations, historical decisions, and audit evidence.

Location| Purpose
"docs/README.md"| Documentation index
"docs/DECISION_LOG.md"| Architecture decisions
"docs/architecture/"| Architecture and lifecycle contracts
"docs/audits/"| Audits, benchmark evidence, and technical reviews
"docs/history/"| Historical plans and archived work
"docs/ops/"| Operational and deployment documentation
"OPERATION_TRUTH.json"| Generated capability and maturity projection
".agents/board.json"| Agent ownership, task, claim, and execution tracking

The project board tracks work. It does not replace code-level verification.

The runtime implementation and its independently reproducible evidence take precedence over stale task descriptions or historical status reports.

---

9. Security and Configuration

Credentials must be supplied through the approved environment or secret-management mechanism.

Never commit:

- API keys.
- Telegram bot tokens.
- Cloud provider credentials.
- User passwords.
- Private signing keys.
- Production secrets.

Optional paid integrations must have explicit operator authorization. An available API key alone must not silently authorize paid operations.

Authentication, authorization, user consent, resource limits, and privacy boundaries must be enforced at the actual execution boundary, not merely documented in the README.

---

10. Roadmap Direction

The immediate engineering priority is not adding more disconnected features.

It is closing the complete creative execution lifecycle:

1. Reconcile the task board with the actual source tree.
2. Complete execution reliability and publication guarantees.
3. Wire provenance reconciliation into the normal runtime.
4. Close the production revision-to-passport relationship.
5. Connect the creative graph to the real Studio execution path.
6. Expand the real-media test surface with explicitly defined fixtures.
7. Obtain independent verification and certification evidence.
8. Publish a release only when the declared release gates are satisfied.

The intended result is a coherent local-first creative platform, not a feature list whose individual entries have disconnected implementations.

---

Project Status

Active development — NOT READY for production certification.

NEXUS AI Agent is being developed toward a verifiable, local-first creative execution platform. Its current capabilities and limitations are reported through repository evidence, runtime truth projections, tests, and audit records.

No multi-region, production-grade, or universal end-to-end certification claim is made.

Version: See "VERSION" and the project changelog.

License: MIT.