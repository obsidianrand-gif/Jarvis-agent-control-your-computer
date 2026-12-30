# Next.js dashboard

The root [`dashboard/`](../dashboard/) app provides the Step 10 Next.js + TypeScript control center. It uses the completed Jarvis memory, scheduler, notification, audit, policy, and model-router APIs; it does not replace them.

See [`dashboard/README.md`](../dashboard/README.md) for `npm run dev`, FastAPI proxy configuration, security boundaries, and screenshot-free verification with `npm run check`.

Quick start:

```bash
cd dashboard
npm install
npm run dev
```

Set `JARVIS_API_URL=http://127.0.0.1:8765` on the Next.js server to connect the running FastAPI control plane. Without it, the app displays explicitly labeled demo data.
