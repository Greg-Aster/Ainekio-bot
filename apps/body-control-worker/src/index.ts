import { BodyControlHub, type WorkerEnv } from "./hub.js";

export { BodyControlHub };

export default {
	async fetch(request: Request, env: WorkerEnv): Promise<Response> {
		const url = new URL(request.url);
		if (
			url.pathname.startsWith("/api/") ||
			url.pathname === "/robot" ||
			url.pathname === "/environment" ||
			url.pathname === "/uplink"
		) {
			const id = env.BODY_CONTROL_HUB.idFromName("primary");
			const stub = env.BODY_CONTROL_HUB.get(id);
			return stub.fetch(request);
		}

		return env.ASSETS.fetch(request);
	},
};
