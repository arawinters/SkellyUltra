import { afterEach, describe, expect, it, vi } from "vitest";
import {
	type BatchEntry,
	batchSpace,
	entryProblems,
	estimateKb,
	filesAfter,
	MAX_FILES,
	replacesFile,
	uploadKbps,
} from "../src/api/batch";
import { orderAfterBatch } from "../src/api/order";
import type { FileEntry, FilesPayload } from "../src/api/types";
import {
	clearQueue,
	type QueueDeps,
	queueCounts,
	queueOf,
	resetQueues,
	runningQueue,
	startQueue,
	subscribeQueues,
	UploadQueue,
} from "../src/api/upload-queue";
import fixture from "./fixtures/files-payload.json";

const base = fixture as FilesPayload;

const audio = (name: string, size = 100, type = "audio/wav") =>
	new File([new Uint8Array(size)], name, { type });

const entry = (stem: string, extra: Partial<BatchEntry> = {}): BatchEntry => ({
	file: audio(`${stem}.wav`),
	stem,
	...extra,
});

const fileEntry = (name: string, fileIndex: number): FileEntry => ({
	...base.files[0],
	name,
	file_index: fileIndex,
});

describe("batch checks", () => {
	it("checks each name, and names that appear twice", () => {
		const entries = [
			entry("boo"),
			{ file: audio("ab.wav"), stem: "a/b" },
			entry(""),
			entry("x".repeat(40)),
			entry("twice"),
			entry("twice"),
			{ file: audio("pic.png", 10, "image/png"), stem: "pic" },
		];
		expect(entryProblems(entries, 33)).toEqual([
			undefined,
			"slash",
			"empty",
			"long",
			"duplicate",
			"duplicate",
			"type",
		]);
	});

	it("counts the files the Skelly will have; replacements add none", () => {
		const files = [fileEntry("hello.mp3", 1), fileEntry("laugh.mp3", 2)];
		expect(
			filesAfter([entry("hello"), entry("new1"), entry("new2")], files),
		).toBe(4);
		expect(replacesFile(entry("laugh"), files)).toBe(true);
		expect(replacesFile(entry("other"), files)).toBe(false);
		const many = Array.from({ length: 28 }, (_, i) =>
			fileEntry(`f${i}.mp3`, i),
		);
		expect(filesAfter([entry("a"), entry("b"), entry("c")], many)).toBe(31);
		expect(31).toBeGreaterThan(MAX_FILES);
	});

	it("estimates space from length at the upload bitrate", () => {
		const settings = base.transfer_settings;
		expect(uploadKbps(settings)).toBe(32);
		expect(
			uploadKbps({
				...settings,
				bitrate: { ...settings.bitrate, override: true, value: "64k" },
			}),
		).toBe(64);
		// 15 s at 32 kbps = 60 KB
		expect(estimateKb(entry("a", { duration: 15 }), 32)).toBe(60);
		// Unknown length: an MP3's own size, otherwise unknown
		expect(
			estimateKb({ file: audio("a.mp3", 4500, "audio/mpeg"), stem: "a" }, 32),
		).toBe(5);
		expect(estimateKb(entry("a", { duration: null }), 32)).toBeNull();
	});

	it("tells whether the batch fits the free space", () => {
		const entries = [
			entry("a", { duration: 15 }),
			entry("b", { duration: 15 }),
			entry("c", { duration: null }),
		];
		expect(batchSpace(entries, 32, 4000)).toEqual({
			neededKb: 120,
			unknown: 1,
			fits: true,
		});
		expect(batchSpace(entries, 32, 100).fits).toBe(false);
		expect(batchSpace(entries, 32, null).fits).toBeNull();
	});
});

describe("orderAfterBatch", () => {
	it("keeps the old order and adds the new files after it", () => {
		expect(orderAfterBatch([3, 1], [7, 5], new Set([1, 3, 5, 7]))).toEqual([
			3, 1, 7, 5,
		]);
	});

	it("drops files no longer there, and lists each once", () => {
		expect(orderAfterBatch([3, 1, 3], [7, 1], new Set([1, 7]))).toEqual([1, 7]);
	});
});

// A Skelly as send_file leaves it: a new file gets the next index and goes
// first in the play order; a replaced file keeps its index and place
function fakeSkelly(start: { files: FileEntry[]; order: number[] }) {
	const state = { files: [...start.files], order: [...start.order] };
	let next = Math.max(0, ...state.files.map((f) => f.file_index)) + 1;
	const failing = new Set<string>();
	const sent: string[] = [];
	const uploaded: string[] = [];
	const deps: QueueDeps = {
		upload: vi.fn(async (file: File) => {
			uploaded.push(file.name);
			return `media-source://media_source/local/skelly_ultra/${file.name}`;
		}),
		send: vi.fn(async (_path: string, filename: string) => {
			sent.push(filename);
			if (failing.has(filename)) {
				throw { code: "home_assistant_error", message: "Transfer timed out" };
			}
			const existing = state.files.find((f) => f.name === filename);
			if (existing) {
				return { filename, file_index: existing.file_index };
			}
			const file = fileEntry(filename, next++);
			state.files.push(file);
			state.order = [file.file_index, ...state.order];
			return { filename, file_index: file.file_index };
		}),
		files: vi.fn(
			async () =>
				({
					...base,
					files: [...state.files],
					file_order: [...state.order],
				}) as FilesPayload,
		),
		writeOrder: vi.fn(async (order: number[]) => {
			state.order = [...order];
		}),
	};
	return { state, deps, failing, sent, uploaded };
}

const requests = (...names: string[]) =>
	names.map((name) => ({
		file: audio(`${name}.wav`),
		filename: `${name}.mp3`,
	}));

describe("upload queue", () => {
	afterEach(() => {
		resetQueues();
	});

	it("sends the files one after another and appends them to the play order", async () => {
		const skelly = fakeSkelly({
			files: [fileEntry("hello.mp3", 1), fileEntry("laugh.mp3", 2)],
			order: [2, 1],
		});
		let inFlight = 0;
		let most = 0;
		const send = skelly.deps.send;
		skelly.deps.send = async (path, name) => {
			inFlight += 1;
			most = Math.max(most, inFlight);
			await new Promise((resolve) => setTimeout(resolve, 1));
			try {
				return await send(path, name);
			} finally {
				inFlight -= 1;
			}
		};
		const queue = new UploadQueue(requests("a", "b", "c"), skelly.deps);
		await queue.start();

		expect(most).toBe(1);
		expect(skelly.sent).toEqual(["a.mp3", "b.mp3", "c.mp3"]);
		expect(queue.snapshot.items.map((i) => i.status)).toEqual([
			"done",
			"done",
			"done",
		]);
		// send_file left [5, 4, 3, 2, 1]; the old order stays first
		expect(skelly.deps.writeOrder).toHaveBeenCalledWith([2, 1, 3, 4, 5]);
		expect(skelly.state.order).toEqual([2, 1, 3, 4, 5]);
		expect(queue.running).toBe(false);
	});

	it("goes on after a failure, and retries without uploading again", async () => {
		const skelly = fakeSkelly({
			files: [fileEntry("hello.mp3", 1)],
			order: [1],
		});
		skelly.failing.add("b.mp3");
		const queue = new UploadQueue(requests("a", "b", "c"), skelly.deps);
		await queue.start();

		const [a, b, c] = queue.snapshot.items;
		expect([a.status, b.status, c.status]).toEqual(["done", "failed", "done"]);
		expect(b.error).toBe("Transfer timed out");
		expect(queueCounts(queue.snapshot)).toMatchObject({
			total: 3,
			done: 2,
			failed: 1,
			current: null,
		});
		expect(skelly.state.order).toEqual([1, 2, 3]);

		skelly.failing.clear();
		queue.retry(b.id);
		await queue.done;
		expect(queue.snapshot.items[1].status).toBe("done");
		expect(queue.snapshot.items[1].error).toBeUndefined();
		// Already in HA's media folder from the first try
		expect(skelly.uploaded).toEqual(["a.wav", "b.wav", "c.wav"]);
		// The batch's files follow the old order, in the order they were queued
		expect(skelly.state.order).toEqual([1, 2, 4, 3]);
	});

	it("marks replaced files, and leaves the order alone with no new file", async () => {
		const skelly = fakeSkelly({
			files: [fileEntry("hello.mp3", 1), fileEntry("laugh.mp3", 2)],
			order: [2],
		});
		const queue = new UploadQueue(requests("hello", "laugh"), skelly.deps);
		await queue.start();
		expect(queue.snapshot.items.map((i) => i.added)).toEqual([false, false]);
		expect(skelly.deps.writeOrder).not.toHaveBeenCalled();
		expect(skelly.state.order).toEqual([2]);
	});

	it("cancels the rest but finishes the file being sent", async () => {
		const skelly = fakeSkelly({ files: [], order: [] });
		let release: () => void = () => {};
		const send = skelly.deps.send;
		skelly.deps.send = async (path, name) => {
			await new Promise<void>((resolve) => {
				release = resolve;
			});
			return send(path, name);
		};
		const queue = new UploadQueue(requests("a", "b", "c"), skelly.deps);
		const done = queue.start();
		await vi.waitFor(() =>
			expect(queue.snapshot.items[0].status).toBe("uploading"),
		);
		expect(queueCounts(queue.snapshot).current).toBe(1);
		queue.cancel();
		expect(queue.snapshot.stopping).toBe(true);
		release();
		await done;
		expect(queue.snapshot.items.map((i) => i.status)).toEqual([
			"done",
			"cancelled",
			"cancelled",
		]);
		expect(skelly.sent).toEqual(["a.mp3"]);

		// Cancelled files can be sent after all
		skelly.deps.send = send;
		queue.retryAll();
		await queue.done;
		expect(skelly.sent).toEqual(["a.mp3", "b.mp3", "c.mp3"]);
		expect(skelly.state.order).toEqual([1, 2, 3]);
	});

	it("calls off an upload to Home Assistant on cancel", async () => {
		const skelly = fakeSkelly({ files: [], order: [] });
		skelly.deps.upload = (_file, signal) =>
			new Promise((_resolve, reject) => {
				signal.addEventListener("abort", () =>
					reject(new DOMException("aborted", "AbortError")),
				);
			});
		const queue = new UploadQueue(requests("a", "b"), skelly.deps);
		const done = queue.start();
		await vi.waitFor(() =>
			expect(queue.snapshot.items[0].status).toBe("preparing"),
		);
		queue.cancel();
		await done;
		expect(queue.snapshot.items.map((i) => i.status)).toEqual([
			"cancelled",
			"cancelled",
		]);
		expect(skelly.sent).toEqual([]);
	});

	it("says when the play order couldn't be put right", async () => {
		const skelly = fakeSkelly({
			files: [fileEntry("hello.mp3", 1)],
			order: [1],
		});
		skelly.deps.writeOrder = async () => {
			throw { message: "Device is busy" };
		};
		const queue = new UploadQueue(requests("a"), skelly.deps);
		await queue.start();
		expect(queue.snapshot.items[0].status).toBe("done");
		expect(queue.snapshot.orderError).toBe("Device is busy");
	});

	it("keeps queues per Skelly and asks before the page closes while one runs", async () => {
		const skelly = fakeSkelly({ files: [], order: [] });
		let release: () => void = () => {};
		const send = skelly.deps.send;
		skelly.deps.send = async (path, name) => {
			await new Promise<void>((resolve) => {
				release = resolve;
			});
			return send(path, name);
		};
		const listener = vi.fn();
		const stop = subscribeQueues(listener);
		const queue = new UploadQueue(requests("a"), skelly.deps);
		const done = startQueue("entry1", queue);
		expect(queueOf("entry1")).toBe(queue);
		expect(runningQueue()).toBe("entry1");
		expect(listener).toHaveBeenCalled();

		const unload = new Event("beforeunload", { cancelable: true });
		window.dispatchEvent(unload);
		expect(unload.defaultPrevented).toBe(true);

		// A running queue isn't dismissed
		clearQueue("entry1");
		expect(queueOf("entry1")).toBe(queue);

		await vi.waitFor(() =>
			expect(queue.snapshot.items[0].status).toBe("uploading"),
		);
		release();
		await done;
		expect(runningQueue()).toBeUndefined();
		const after = new Event("beforeunload", { cancelable: true });
		window.dispatchEvent(after);
		expect(after.defaultPrevented).toBe(false);

		clearQueue("entry1");
		expect(queueOf("entry1")).toBeUndefined();
		stop();
	});
});
