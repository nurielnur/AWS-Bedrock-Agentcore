# Evidence: Memory Across Two Sessions

- Run at: 2026-11-27T18:09:34+00:00
- Actor (JWT `sub`): `c05c090c-d001-70db-83bf-f0fc9e1fdfe2`
- Session A: `8a60022d-07f6-4de3-8092-4992f73bab6c`
- Session B: `1e0a59b3-fc88-4d50-8643-da4af446077a`
- Clean start: deleted 6 earlier record(s) mentioning eu-west-1 before session A
- Long-term extraction took: ~63s (only records created after session A started count)

## Session A

**User:** My preferred AWS region is eu-west-1.

**Agent:** Thanks for letting me know that your preferred AWS region is eu-west-1. How can I assist you today? Whether you need help with order status, product information, warranties, or anything else, I'm here to support you.

## Long-term memory records

- `/users/c05c090c-d001-70db-83bf-f0fc9e1fdfe2/preferences`: {"context":"Setting up or deploying AWS cloud resources","preference":"Preferred AWS region is eu-west-1","categories":["AWS","cloud regions","cloud infrastructure"]}
- `/users/c05c090c-d001-70db-83bf-f0fc9e1fdfe2/facts`: The user's preferred AWS region is eu-west-1.

## Session B (new session)

**User:** What is my preferred AWS region?

**Agent:** Hello! I can see that your preferred AWS region is **eu-west-1**, as mentioned in your preferences. 

Is there anything specific you'd like to discuss or any help you need with setting up or deploying AWS cloud resources in that region?

**Result:** PASS
