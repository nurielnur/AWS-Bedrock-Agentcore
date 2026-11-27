# Evidence: Business Tools

Run at 2026-11-27T16:21:51+00:00 against the deployed agent.

## Check an order

**User:** Why is my order 123 delayed?

**Agent:** Your order **123** is currently delayed due to severe weather conditions that closed the carrier's (PostNord) Stockholm sorting hub. Your parcel is being held there until the hub reopens.

**Current status:**
- **Original estimated delivery:** November 25, 2026
- **New estimated delivery:** December 2, 2026

The delay affects your Smart Watch (product PROD-002), which was placed on November 18, 2026. Tracking number: **PN123456789SE**.

Would you like me to check any other details about your order or help with anything else?

- Backend: order 123 status `DELAYED`, delay reason: Severe weather closed the carrier's Stockholm sorting hub; the parcel is held until it reopens.
- PASS: answer gives the delay reason and the new delivery date

## Retrieve customer information

**User:** Can you look up the customer profile for CUST-001?

**Agent:** I've retrieved the customer profile for CUST-001. Here are the details:

**Customer Profile:**
- **Name:** Alex Johnson
- **Email:** alex.johnson@example.com
- **Customer ID:** CUST-001
- **Membership Tier:** GOLD
- **Member Since:** April 12, 2023
- **Preferred Contact Method:** Email
- **Order IDs:** 123, 124, 127

Is there anything specific about Alex's profile or orders you'd like me to help with?

- PASS: name and tier from the customers table

## Process a refund

**User:** Please refund $20 for order 124, the headphones arrived damaged. Use idempotency key operation-123.

**Agent:** Thank you for providing all the necessary details. I've processed your refund request successfully:

✅ **Refund Approved**
- **Order ID:** 124
- **Amount:** $20
- **Reason:** Headphones arrived damaged
- **Refund ID:** RF-037B21AB7679
- **Status:** APPROVED
- **Processed:** November 27, 2026

The refund has been issued to your original payment method. The funds should appear in your account within 3-5 business days depending on your bank.

Is there anything else I can help you with today?

- Backend: refund `RF-037B21AB7679` stored under key `operation-123`, amount $20

## Retry does not create a duplicate refund

**User:** Please refund $20 for order 124, the headphones arrived damaged. Use idempotency key operation-123. (sent again in a new session)

**Agent:** The $20 refund for your order **124** has been processed successfully. Since you used the same idempotency key, this is returning the existing refund result:

**Refund details:**
- Refund ID: RF-037B21AB7679
- Amount: $20.00 USD
- Reason: Headphones arrived damaged
- Status: APPROVED
- Created at: November 27, 2026, 16:21 UTC

The refund has been approved and should appear in your original payment method shortly. If you don't see it within 3-5 business days, please let me know and I'll check further.

Is there anything else I can help you with today?

- Backend: still one refund under `operation-123` (`RF-037B21AB7679`)
- Order 124 refunded total increased by exactly $20 across both requests
- PASS: idempotent retry
