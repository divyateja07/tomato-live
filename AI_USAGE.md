# AI assistance disclosure

This project was developed with ChatGPT under the competition's explicit permission to use AI tools. The AI assistant generated the initial architecture recommendation, implementation, SQL schema, API handlers, JWT and webhook logic, dispatch worker, SSE tracking, support tools, tests, simulator, container/deployment config and documentation. It then executed and debugged the code locally, including a real network SSE test and a 300-order / 100-rider simulation. No third-party competition solution was copied.

The architecture was simplified from an initially proposed PostgreSQL/Redis deployment to a file-backed SQLite WAL solution with spatial R*Tree and a durable SQL queue so that it could be implemented, run and verified in a single process. This choice and its limitations are explained in ARCHITECTURE.md.

AI-generated code still requires the contestant's own review. The contestant should run the examples, read the modules, independently explain the design and verify commit/deployment state before signing the competition declaration. The project should not be represented as independently written without AI assistance. The optional external support model path is implemented and mocked in tests; no live model account was used during local testing.

Test-only credentials in the integration test source are synthetic and unrelated to the actual live deployment. Real secrets must be privately configured on the selected host.
