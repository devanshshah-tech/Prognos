---
slug: /changelog
sidebar_label: Changelog
description: Released PROGNOS features and fixes, organized by version and deployment date.
---

# Changelog

PROGNOS versions mark verified application deployments. Dates below are in India Standard Time (IST), and earlier entries have been numbered retrospectively using deployment history. The GitHub release links identify the application code for each version. Documentation-only changes may be published between application releases.

Historical releases preserve the original deployed code. Use the latest release for current dependency updates.

**21 December 2026 — Domain update.** PROGNOS is now available at [prognos.sureshots.in](https://prognos.sureshots.in/). This hosting change retains the v0.8.3 application release and existing workspace records.

## [v0.10.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.10.1) - 27 December 2026

- Deleting a workspace now marks its memberships **Closed** and releases empty Drive connections (workspaces with zero patients and zero visits) so the same Google account is not locked out of future workspaces.
- Prevented creating a workspace or inviting an owner whose Google account already stores photos for another workspace, and added clearer Google Drive OAuth callback error messages.
- Added an explicit authenticator-app reminder on **Upgrade to hospital**, replaced plain-text `409` invitation conflict responses with a themed page, and simplified the direct Google sign-in fallback page into a centered card.
- Locked the selected plan type after manual UPI payment details are submitted, removed the bank name from applicant payment help text, and added **Flag mismatch** for MFA-authenticated platform administrators.
- Hid the redundant **Location** dropdown on the legacy **Find patient records** form while keeping historical case namespaces distinct.

## [v0.10.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.10.0) - 26 December 2026

- Redesigned the interface with a cohesive calm sage/teal visual system, light/dark/system themes, a sticky header with an inline PROGNOS mark, a focused two-column public hero, and a balanced 2x2 action hub for signed-in users.
- Replaced dense text lists with structured rows, tabular numerals, and semantic status pills across **Recent visits**, **Find patient records**, **Manage Assistants**, **Manage staff**, **Treatment sites**, **Photo storage**, and workspace directories.
- Refined the **Before & After** comparison stage, **Visit details**, **Save confirmation**, and mobile capture form checkbox rows; fixed vertical spacing in **Manage hospital administrators** and **Members & access**.
- Started Google sign-in and workspace application sign-in directly via CSRF-protected POST, removing the redundant intermediate confirmation step.
- Updated first-time clinic and hospital activation notices to point directly to **Photo storage** with the same Gmail account, and hid **Revoke invitation** on already-expired invitations.

## [v0.9.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.9.0) - 26 December 2026

- Completed the v0.9 workspace application preview with temporary, environment-configured manual UPI QR payment collection (rendering EMVCo/BharatQR merchant payloads and `upi://pay` URIs privately as PNG with `no-store`).
- Allowed applicants to submit their UPI sender name and optional reference/UTR while automated email verification and Razorpay checkout remain paused.
- Added MFA-protected manual receipt confirmation on **Applications & Payments**, recorded separately from provider-verified payments before granting workspace access.
- Added helpline contact details on the payment QR page and clarified Gmail storage guidance on **Get PROGNOS**.

## [v0.9.0-preview.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.9.0-preview.1) - 22 December 2026

- A temporary public workspace registration preview introduces Clinic and Hospital pricing, Google applicant sign-in, and application details. Email verification and payment collection are unavailable pending setup. Platform approval requires verified payment.

## [v0.8.3](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.8.3) - 21 December 2026

- Administrators with a single active workspace and no pending invitations open that workspace directly from the homepage workspace button. Administrators with multiple memberships or pending invitations continue to see the workspace directory.

## [v0.8.2](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.8.2) - 21 December 2026

- Assistant management is available through **Manage Assistants** in the hospital workspace. Duplicate hospital administrator homepage shortcuts have been removed.

## [v0.8.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.8.1) - 21 December 2026

- Clinic doctors can accept invitations, use clinical tools, manage assistants and treatment sites, and authorize Google Drive with their verified Google sign-in without mandatory application MFA. Hospital and platform administrator authenticator requirements continue to apply.
- Clinic doctors who previously enrolled an authenticator can manage it from their clinic dashboard.

## [v0.8.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.8.0) - 21 December 2026

- Single-doctor clinic workspaces offer automatic treating doctor assignment, a simplified clinical dashboard and optional assistant access without academic batch requirements.
- Clinics use independent verified Google Drive storage and can add treatment sites. Existing hospital workspaces retain their current workflows.
- A clinic can be upgraded to a hospital with confirmation while retaining its visits, photographs, memberships and storage connection.
- A new clinic onboarding tutorial guides doctors through invitation acceptance, photo storage and first use.

## [v0.7.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.7.1) - 21 December 2026

- Camera capture requests higher-resolution frames on the selected camera while preserving its original proportions. Devices that reject the upgrade continue to support ordinary capture.

## [v0.7.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.7.0) - 21 December 2026

- Existing-record Google Drive storage can be reauthorized from Photo storage by its verified original owner. Existing folders and photo references are checked before a replacement connection is activated.
- A new hospital workspace becomes clinically available after Drive verification and selection of an active default treating doctor.
- A treating hospital administrator can select themselves as the default doctor. Redundant self-doctor invitations are prevented or safely cleared.
- Hospital workspace management now supports member visibility, multiple administrators, invitation management and confirmed closure of suspended workspaces while preserving clinical history.

## [v0.6.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.6.0) - 20 December 2026

- Treatment sites are independently selectable from the treating doctor. Central OPD is the default, with additional peripheral OPDs and camp sites.
- Hospital administrator clinical shortcuts and assistant access workflows were consolidated.
- Full-screen camera capture includes pinch zoom, a shutter, temporary staged photos, and a tick to confirm photos into the visit queue.
- Rear camera selection is consistent on repeated openings, with an explicit front/rear flip and native preview proportions.
- Improved browser-reported flashlight handling, digital zoom fallback, optional flash on capture, and Android Quick Settings guidance. Physical illumination depends on device and browser support.
- Photo storage displays connection-specific status and suitable connect or reconnect actions.

## [v0.5.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.5.1) - 17 December 2026

- Refined record search and photo comparison layouts.
- Published the PROGNOS help center with clinical guides, role reference and workflow explanations.

## [v0.5.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.5.0) - 16 December 2026

- Grouped hospital-wide review by treating doctor.
- Added sharing of selected visits or all current visits under the treating doctor's care.
- Improved doctor invitation and assistant access separation, including assigned peripheral visits in personal review.
- Displayed the signed-in role in the page header.

## [v0.4.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.4.1) - 15 December 2026

- Added previous and next photo controls to the private viewer.
- Clarified Organization Records on the hospital administrator homepage.

## [v0.4.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.4.0) - 11 December 2026

- Introduced hospital-scoped workspaces, invitations, administrator onboarding, treating doctor selection and workspace Drive connection support during the 10-11 December rollout.
- Separated hospital setup from clinical shortcuts and introduced PROGNOS branding.
- Doctors can select the treating doctor during capture, sign out directly from their workspace, and use the photo viewer in personal review.

## [v0.3.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.3.0) - 9 December 2026

- Added privately delivered thumbnails to visit and comparison views.
- Improved comparison photo selection and preserved original image access checks.

## [v0.2.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.2.0) - 24 November 2026

- Grouped matching same-day retakes in clinical review while preserving historical visit numbers and photo references.
- Added comparison rotation and displayed the recorded submitting assistant in visit details.

## [v0.1.1](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.1.1) - 28 October 2026

- Added a public homepage and privacy policy.
- Updated authentication and application dependencies with dependency consistency and security audit checks.

## [v0.1.0](https://github.com/devanshshah-tech/Prognos/releases/tag/v0.1.0) - 20 October 2026

- Established the reviewed application baseline with Google sign-in, consented patient visits, validated private photographs and controlled storage access.
- Added persistent save confirmation, upload feedback, and location-specific Drive storage.
- Improved spreadsheet-based assistant access, batch management, private photo zoom and pan, and recent visit date filters.

For day-to-day instructions, see [Get started](./index.md).
