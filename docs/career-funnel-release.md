# Career funnel configuration and release

Production serves Operations and Messaging independently. This Messaging
revision pins Operations to the reviewed career-funnel head
(`docker-compose.production.yml` `operations:` anchor, asserted by
`tests/test_production_compose_contract.py`). Messaging also checks at run time
that Operations answers `/internal/v1/career-funnel/contract` with the same
contract version (2) and pauses the funnel otherwise, so a mismatched pair of
releases cannot project enquiries or send messages.

## Release (only after owner approval)

1. Record both served versions and image IDs. Back up both data volumes and
   databases using the existing procedure.
2. If Operations main has moved, re-pin the anchor and its contract test to the
   merge commit in the same commit, as the pipeline requires.
3. Deploy Operations first with `CAREER_FUNNEL_ENABLED=false` (migration 042 is
   additive). Then deploy Messaging. Check both `/version` endpoints with
   `scripts/check_production_revisions.sh`.
4. Roll back with the existing per-service procedures.

## Before enabling (owner actions — nothing here can be automated)

- **Prices.** Approve `CAREER_APPROVED_OFFERS` (only `resume_review`,
  `career_coaching`, `mock_interview`): `price_minor`, `referral_commission_minor`
  for referral partners, `approval_reference`, optional partial payment. ₹5,00,000
  a month from 50 customers needs an average company share of ₹10,000 per
  customer after referral commission; the dashboard shows sales needed per offer.
- **Payment gateway.** Create Razorpay API keys and a webhook for
  `payment_link.paid`, `payment_link.partially_paid`, `payment_link.expired`,
  `payment_link.cancelled` and `refund.processed` to
  `https://<operations>/public/career-payments/razorpay-webhook`. Set
  `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`.
  All career payments must use the payment link; nothing else is counted.
- **Privacy notice.** Publish the notice (purpose, data kept, retention, rights,
  grievance contact) and set `CAREER_PRIVACY_NOTICE_URL`. Intake stays off until then.
- **Consultants.** 500 qualified enquiries a month need about 250 consultation
  hours. Add schedules for several consultants; the dashboard warns when the next
  14 days have fewer free slots than expected bookings.
- **WhatsApp templates.** Messages outside the 24-hour window need approved
  templates named `career_<kind>` (e.g. `career_booking_reminder_24h`,
  `career_payment_reminder`) in `config/whatsapp_templates.yaml`; without them
  those messages are listed for staff follow-up instead of being sent.
- Other settings: `CAREER_BOOKING_SECRET` (≥32 random characters, Operations),
  `CAREER_CONSULTATION_SOURCE_CODES` (approved placements; a `direct` code covers
  messages without a source line), `CAREER_AUTOMATED_FOLLOWUPS` (enable after
  test accounts complete the journey).

## What the candidate receives

Invite (with booking link and privacy notice) and at most one reminder within 23
hours of consent; a single question if the role or timeline is missing; booking
confirmation; reminders 24 hours and 1 hour before; notice and re-booking link
if staff cancel or the candidate misses the call; quote with payment link; one
payment reminder after 48 hours; payment and refund receipts. STOP (several
languages) ends all automated messages; START or a new consent message resumes;
"delete my data" erases the enquiry in both services.
