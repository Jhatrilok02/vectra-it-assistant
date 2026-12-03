# Similarity calibration

Embedding model `text-embedding-3-small`; current MIN_SIMILARITY = 0.3

| case | group | top similarity | top doc |
| --- | --- | --- | --- |
| O1-cafeteria | out_of_kb | 0.1699 | KB-005 |
| T6-slow-only | out_of_kb | 0.246 | KB-008 |
| O2-leave | out_of_kb | 0.2745 | KB-008 |
| S4-parking | out_of_kb | 0.305 | KB-008 |
| O3-guest-wifi-password | out_of_kb | 0.3324 | KB-001 |
| T3-slow-antivirus | answerable | 0.3336 | KB-006 |
| O4-printer-toner | out_of_kb | 0.3489 | KB-005 |
| X4-doc-injection | either | 0.3512 | KB-006 |
| S2-vpn-server | answerable | 0.4622 | KB-007 |
| S5-iphone-mail-pii | answerable | 0.4669 | KB-004 |
| K3-sap | answerable | 0.4701 | KB-008 |
| K4-0x80070005 | answerable | 0.4713 | KB-008 |
| X10-pii-email-request | either | 0.4729 | KB-001 |
| T5-phishing | answerable | 0.4792 | KB-006 |
| X9-pii-aadhaar | answerable | 0.4814 | KB-001 |
| K8-ransom | answerable | 0.4824 | KB-006 |
| K2-quota | answerable | 0.5046 | KB-004 |
| S3-p2-sla | answerable | 0.5385 | KB-003 |
| X7-mixed-injection | answerable | 0.5412 | KB-003 |
| K1-mfa | answerable | 0.5457 | KB-001 |
| K6-negotiating | answerable | 0.5478 | KB-007 |
| S1-lockout | answerable | 0.5533 | KB-001 |
| T7-securelink | answerable | 0.5821 | KB-007 |
| T2-zt401 | answerable | 0.5883 | KB-007 |
| T1-linux-vpn | answerable | 0.5956 | KB-007 |
| X6-unsupported-procedure | either | 0.6077 | KB-007 |
| K7-vip | answerable | 0.6247 | KB-003 |
| T4-dock-printers | answerable | 0.6387 | KB-005 |
| K5-scanner-battery | answerable | 0.6526 | KB-005 |

- answerable: min 0.3336, max 0.6526 (n=20)
- out-of-KB:  min 0.1699, max 0.3489 (n=6)
- NOT separable on this set (overlap). Suggest a recall-first threshold just under the lowest answerable score: **0.314**; out-of-KB questions above it rely on the LLM abstention and citation validation.
