# Career funnel configuration and release

Production serves Operations and Messaging independently. The Operations release updates and checks Operations. Syncing the Messaging checkout in that workflow leaves its existing container in service. Use a reviewed Messaging revision as well as a reviewed Operations revision.

1. Record both served versions and the image IDs of the two live services. Back up both service data volumes and databases using the existing procedure.
2. Verify the tested Operations checkout and the Compose Operations pin. Verify that the Compose build context for Messaging resolves to the reviewed Messaging checkout. The host's Marketing configuration checkout and the build context can be different paths.
3. After approval, deploy Operations through its pinned release. Keep the funnel switches off during binary rollout. Use the host Compose wrapper's existing configuration and release layers for Messaging. Set RELEASE_SHA_MARKETING to the reviewed Marketing commit. Build marketing-api and marketing-migrate, run marketing-migrate against the existing Marketing DB and require exit zero, then recreate only marketing-api from the built image with --no-deps. Preserve the previous image and SHA for rollback. Persist the reviewed Messaging SHA in the host release configuration.
4. Check both health endpoints and run scripts/check_production_revisions.sh with the two approved public URLs and SHAs. Restore the saved Messaging image if verification fails. Use the existing Operations rollback for an Operations failure.

Passing tests, independent Claude review of the exact changes, and owner approval are required before deployment.

## Enabling the funnel

- Enable CAREER_FUNNEL_ENABLED on both services. Leave CAREER_AUTOMATED_FOLLOWUPS off until test accounts complete the journey.
- Configure a randomly generated CAREER_BOOKING_SECRET of at least 32 characters on Operations. The private link uses the URL fragment. Rotation invalidates existing links.
- Configure approved first-touch source codes in CAREER_CONSULTATION_SOURCE_CODES. Use permitted placements and ask the candidate to send the affirmative consultation message themselves.
- Add staffed 30-minute consultation slots with Meet or Zoom links from the Operations candidate menu. Coordinate shared staff availability before opening times.
- Configure CAREER_APPROVED_OFFERS with approved price_minor, company_share_minor, and approval_reference. Permitted codes are resume_review, career_coaching, and mock_interview. Whole-rupee prices are required. Leave the map empty until actual terms are approved. Freeze the quote against the matching candidate after the consultation. Upload a receipt or reconcile an existing verified receipt for that candidate and exact quote amount. The ledger share and approved share are shown separately.
- Automated follow-ups use the original consent channel. The invitation is followed by at most one reminder, 18 hours later and within 23 hours of consent. Booking, opt-out, staff handling, and uncertain delivery stop follow-up. WhatsApp also enforces its provider window.
