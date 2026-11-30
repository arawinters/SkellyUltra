// A queue of files to send to one Skelly, one after another.
//
// The Skelly takes one transfer at a time over BLE, and each takes 10-60 s,
// so a batch is sent in turn: each file is uploaded to Home Assistant's
// media folder, then sent with send_file (which converts it, transfers it,
// restores a replaced file's settings and fixes the play order, like any
// single upload). A failed file doesn't stop the rest and can be retried.
//
// The queue lives in the browser, not in the integration: the files are on
// the user's computer, so the browser has to upload them anyway, and
// send_file already does everything per file. To keep running while the
// user looks at another page of Home Assistant (which removes the panel),
// queues are kept here, outside the panel, one per Skelly. Closing or
// reloading the tab ends the queue after the file being transferred; the
// page asks before it closes while a queue runs.

import { errorMessage, type SentFile } from "./actions";
import { orderAfterBatch, sameOrder } from "./order";
import type { FilesPayload } from "./types";

export type QueueStatus =
	| "queued"
	// Being uploaded to Home Assistant
	| "preparing"
	// Being sent to the Skelly; the transfer state has its progress
	| "uploading"
	| "done"
	| "failed"
	| "cancelled";

export interface QueueItem {
	readonly id: number;
	readonly file: File;
	// The name on the Skelly, with .mp3
	readonly filename: string;
	readonly status: QueueStatus;
	readonly error?: string;
	// Media source ID once uploaded to HA, so a retry doesn't upload again
	readonly filePath?: string;
	// The file's index on the Skelly once sent (null if send_file couldn't
	// tell it)
	readonly fileIndex?: number | null;
	// Sent as a new file, not replacing one
	readonly added?: boolean;
}

export interface QueueSnapshot {
	readonly items: readonly QueueItem[];
	readonly running: boolean;
	// Cancel was pressed: the queue stops after the current file
	readonly stopping: boolean;
	// Why the play order couldn't be put right after the batch, if it couldn't
	readonly orderError?: string;
}

export interface QueueDeps {
	// Uploads a file to Home Assistant; returns its media source ID. Throws
	// with a message fit to show.
	upload(file: File, signal: AbortSignal): Promise<string>;
	// Sends an uploaded file to the Skelly (send_file)
	send(filePath: string, filename: string): Promise<SentFile | undefined>;
	// The Skelly's files and play order as the integration has them now;
	// undefined if they can't be read
	files(): Promise<FilesPayload | undefined>;
	// Writes the play order (file indices of the enabled files)
	writeOrder(order: number[]): Promise<void>;
}

export interface QueueRequest {
	file: File;
	filename: string;
}

let nextId = 1;

export class UploadQueue {
	private _items: QueueItem[];
	private _running = false;
	private _stopping = false;
	private _orderError?: string;
	private _abort?: AbortController;
	private _snapshot: QueueSnapshot;
	private readonly _listeners = new Set<() => void>();
	// Resolves when the current run ends (for tests and the panel)
	private _done: Promise<void> = Promise.resolve();

	constructor(
		requests: readonly QueueRequest[],
		private readonly _deps: QueueDeps,
	) {
		this._items = requests.map((r) => ({
			id: nextId++,
			file: r.file,
			filename: r.filename,
			status: "queued",
		}));
		this._snapshot = this._makeSnapshot();
	}

	// The queue's state; a new object after every change, so it can be
	// passed to a Lit element as a property
	get snapshot(): QueueSnapshot {
		return this._snapshot;
	}

	get running(): boolean {
		return this._running;
	}

	get done(): Promise<void> {
		return this._done;
	}

	// Calls listener after every change; returns a function that stops it
	subscribe(listener: () => void): () => void {
		this._listeners.add(listener);
		return () => this._listeners.delete(listener);
	}

	// Sends the queued files, unless a run is going already
	start(): Promise<void> {
		if (!this._running) {
			this._done = this._run();
		}
		return this._done;
	}

	// Takes the files not sent yet off the queue. A file being uploaded to
	// HA is called off; one being transferred to the Skelly is finished (the
	// transfer bar's Cancel stops that one).
	cancel(): void {
		if (!this._running) {
			return;
		}
		this._stopping = true;
		this._abort?.abort();
		this._items = this._items.map((item) =>
			item.status === "queued" ? { ...item, status: "cancelled" } : item,
		);
		this._changed();
	}

	// Queues a failed or cancelled file again, and starts if idle
	retry(id: number): void {
		this._requeue((item) => item.id === id);
	}

	// Queues every failed or cancelled file again, and starts if idle
	retryAll(): void {
		this._requeue(() => true);
	}

	private _requeue(which: (item: QueueItem) => boolean): void {
		let any = false;
		this._items = this._items.map((item) => {
			if (
				which(item) &&
				(item.status === "failed" || item.status === "cancelled")
			) {
				any = true;
				return { ...item, status: "queued", error: undefined };
			}
			return item;
		});
		if (!any) {
			return;
		}
		this._changed();
		// A run going on picks it up; once Cancel was pressed, that run takes
		// it off again when it ends (the panel doesn't offer Retry then)
		void this.start();
	}

	private async _run(): Promise<void> {
		this._running = true;
		this._stopping = false;
		this._orderError = undefined;
		this._changed();
		try {
			const before = await this._readFiles();
			// The order to keep: what was enabled before this batch. On a retry
			// the batch's files sent earlier are taken out, to go after it.
			const sentBefore = new Set(this._addedIndices());
			const keep = before?.file_order.filter((i) => !sentBefore.has(i));
			const names = new Set(before?.files.map((f) => f.name) ?? []);
			for (;;) {
				const item = this._items.find((i) => i.status === "queued");
				if (!item || this._stopping) {
					break;
				}
				await this._sendOne(item.id, names);
			}
			if (keep) {
				await this._fixOrder(keep);
			}
		} finally {
			this._running = false;
			this._stopping = false;
			this._abort = undefined;
			// Cancelled while a retry was queued: it stays off the queue
			this._items = this._items.map((item) =>
				item.status === "queued" ? { ...item, status: "cancelled" } : item,
			);
			this._changed();
		}
	}

	private async _sendOne(id: number, names: ReadonlySet<string>) {
		let item = this._update(id, { status: "preparing" });
		let filePath = item.filePath;
		if (filePath === undefined) {
			const abort = new AbortController();
			this._abort = abort;
			try {
				filePath = await this._deps.upload(item.file, abort.signal);
			} catch (err) {
				this._update(
					id,
					abort.signal.aborted
						? { status: "cancelled" }
						: { status: "failed", error: errorMessage(err) },
				);
				return;
			} finally {
				this._abort = undefined;
			}
			if (abort.signal.aborted) {
				this._update(id, { status: "cancelled", filePath });
				return;
			}
		}
		item = this._update(id, { status: "uploading", filePath });
		try {
			const sent = await this._deps.send(filePath, item.filename);
			this._update(id, {
				status: "done",
				fileIndex: sent?.file_index ?? null,
				added: !names.has(sent?.filename ?? item.filename),
			});
		} catch (err) {
			this._update(id, { status: "failed", error: errorMessage(err) });
		}
	}

	// The new files the batch sent, in the order they were queued
	private _addedIndices(): number[] {
		return this._items
			.filter(
				(item) =>
					item.status === "done" &&
					item.added &&
					typeof item.fileIndex === "number",
			)
			.map((item) => item.fileIndex as number);
	}

	// send_file makes each new file first in the play order. After the batch
	// the files enabled before keep their order, and the new ones follow in
	// the order they were queued.
	private async _fixOrder(keep: readonly number[]): Promise<void> {
		const added = this._addedIndices();
		if (!added.length) {
			return;
		}
		const now = await this._readFiles();
		if (!now) {
			this._orderError = "the file list couldn't be read";
			return;
		}
		const present = new Set(now.files.map((f) => f.file_index));
		const order = orderAfterBatch(keep, added, present);
		if (sameOrder(order, now.file_order)) {
			return;
		}
		try {
			await this._deps.writeOrder(order);
		} catch (err) {
			this._orderError = errorMessage(err);
		}
	}

	private async _readFiles(): Promise<FilesPayload | undefined> {
		try {
			return await this._deps.files();
		} catch {
			return undefined;
		}
	}

	private _update(id: number, changes: Partial<QueueItem>): QueueItem {
		let updated: QueueItem | undefined;
		this._items = this._items.map((item) => {
			if (item.id !== id) {
				return item;
			}
			updated = { ...item, ...changes };
			return updated;
		});
		this._changed();
		return updated as QueueItem;
	}

	private _makeSnapshot(): QueueSnapshot {
		return {
			items: this._items,
			running: this._running,
			stopping: this._stopping,
			orderError: this._orderError,
		};
	}

	private _changed(): void {
		this._snapshot = this._makeSnapshot();
		for (const listener of [...this._listeners]) {
			listener();
		}
		notifyQueues();
	}
}

// Counts for the queue's heading: "3 of 7"
export function queueCounts(snapshot: QueueSnapshot): {
	total: number;
	// Done, failed or cancelled
	finished: number;
	done: number;
	failed: number;
	cancelled: number;
	// 1-based number of the file being sent, or null
	current: number | null;
} {
	const { items } = snapshot;
	const count = (status: QueueStatus) =>
		items.filter((i) => i.status === status).length;
	const index = items.findIndex(
		(i) => i.status === "preparing" || i.status === "uploading",
	);
	const done = count("done");
	const failed = count("failed");
	const cancelled = count("cancelled");
	return {
		total: items.length,
		finished: done + failed + cancelled,
		done,
		failed,
		cancelled,
		current: index === -1 ? null : index + 1,
	};
}

// The queues, one per Skelly (by entry_id), kept while the panel is away

const queues = new Map<string, UploadQueue>();
const queueListeners = new Set<() => void>();

export const queueOf = (entryId: string): UploadQueue | undefined =>
	queues.get(entryId);

// Makes queue the Skelly's queue (replacing a finished one) and starts it
export function startQueue(entryId: string, queue: UploadQueue): Promise<void> {
	queues.set(entryId, queue);
	return queue.start();
}

// Forgets a Skelly's queue once it has ended
export function clearQueue(entryId: string): void {
	const queue = queues.get(entryId);
	if (queue && !queue.running) {
		queues.delete(entryId);
		notifyQueues();
	}
}

// entry_id of the Skelly whose queue is sending, if any
export function runningQueue(): string | undefined {
	for (const [entryId, queue] of queues) {
		if (queue.running) {
			return entryId;
		}
	}
	return undefined;
}

// Calls listener after any queue changes; returns a function that stops it
export function subscribeQueues(listener: () => void): () => void {
	queueListeners.add(listener);
	return () => queueListeners.delete(listener);
}

// While a queue runs, closing or reloading the page asks first
const onBeforeUnload = (ev: BeforeUnloadEvent) => {
	ev.preventDefault();
	ev.returnValue = "";
};
let guarding = false;

function notifyQueues(): void {
	const running = runningQueue() !== undefined;
	if (running !== guarding && typeof window !== "undefined") {
		guarding = running;
		if (running) {
			window.addEventListener("beforeunload", onBeforeUnload);
		} else {
			window.removeEventListener("beforeunload", onBeforeUnload);
		}
	}
	for (const listener of [...queueListeners]) {
		listener();
	}
}

// For tests: forgets every queue
export function resetQueues(): void {
	queues.clear();
	notifyQueues();
}
