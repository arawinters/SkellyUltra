// Checks for a batch of files picked in the add dialog's Upload tab, before
// any of them is sent: the names, the device's file limit and its free space.

import {
	type FilenameProblem,
	filenameOf,
	filenameProblem,
	suggestStem,
} from "./filename";
import { type UploadProblem, uploadProblem } from "./media";
import type { FileEntry, TransferSettings } from "./types";

// The Skelly app refuses to upload once a device has this many files
// (PROTOCOL.md §10). The integration doesn't enforce it for single uploads,
// but a batch can easily cross it, so the dialog checks it up front.
export const MAX_FILES = 30;

// The bitrate uploads are converted to without the override (PROTOCOL.md §15)
const DEFAULT_KBPS = 32;

// One picked file and the name it will get on the Skelly
export interface BatchEntry {
	file: File;
	stem: string;
	// The file's length in seconds, once the browser has read it; null if it
	// couldn't (then the free space check falls back to the file's size)
	duration?: number | null;
}

// "duplicate": another file of the batch has the same name
export type EntryProblem = UploadProblem | FilenameProblem | "duplicate";

// A new entry for a picked file, named after it
export const batchEntry = (file: File, maxLength: number): BatchEntry => ({
	file,
	stem: suggestStem(file.name, maxLength),
});

// Why each entry can't be sent, or undefined where it can. What's wrong with
// the file itself comes first, then its name.
export function entryProblems(
	entries: readonly BatchEntry[],
	maxLength: number,
): (EntryProblem | undefined)[] {
	const counts = new Map<string, number>();
	for (const entry of entries) {
		const name = filenameOf(entry.stem);
		counts.set(name, (counts.get(name) ?? 0) + 1);
	}
	return entries.map(
		(entry) =>
			uploadProblem(entry.file) ??
			filenameProblem(entry.stem, maxLength) ??
			((counts.get(filenameOf(entry.stem)) ?? 0) > 1 ? "duplicate" : undefined),
	);
}

// Whether an entry's name is already on the Skelly (sending replaces it)
export const replacesFile = (
	entry: BatchEntry,
	files: readonly FileEntry[],
): boolean => files.some((f) => f.name === filenameOf(entry.stem));

// How many files the Skelly will have after the batch: replaced files don't
// add one
export function filesAfter(
	entries: readonly BatchEntry[],
	files: readonly FileEntry[],
): number {
	const present = new Set(files.map((f) => f.name));
	const added = new Set(
		entries.map((e) => filenameOf(e.stem)).filter((name) => !present.has(name)),
	);
	return present.size + added.size;
}

// The bitrate uploads are converted to, in kbps ("64k" -> 64)
export function uploadKbps(settings: TransferSettings | undefined): number {
	const bitrate = settings?.bitrate;
	const value = bitrate?.override ? bitrate.value : bitrate?.default;
	const kbps = Number.parseInt(value ?? "", 10);
	return Number.isFinite(kbps) && kbps > 0 ? kbps : DEFAULT_KBPS;
}

// About how much space a file takes on the Skelly once converted, in KB as
// the device counts free space (the app compares ceil(bytes / 1000)). From
// its length if known; an MP3's own size otherwise (an upper bound at the
// default bitrate); null if neither is known.
export function estimateKb(entry: BatchEntry, kbps: number): number | null {
	if (typeof entry.duration === "number" && Number.isFinite(entry.duration)) {
		return Math.ceil((entry.duration * kbps) / 8);
	}
	if (entry.file.type === "audio/mpeg") {
		return Math.ceil(entry.file.size / 1000);
	}
	return null;
}

export interface BatchSpace {
	// Estimated space the batch needs, of the files whose size could be told
	neededKb: number;
	// Files whose size couldn't be told (still being read, or unreadable)
	unknown: number;
	// false if the batch doesn't fit, null if the free space is unknown
	fits: boolean | null;
}

// Whether the batch fits in the Skelly's free space. Replaced files are
// counted in full, since their current size isn't known: the check errs on
// the safe side.
export function batchSpace(
	entries: readonly BatchEntry[],
	kbps: number,
	freeKb: number | null,
): BatchSpace {
	let neededKb = 0;
	let unknown = 0;
	for (const entry of entries) {
		const kb = estimateKb(entry, kbps);
		if (kb === null) {
			unknown += 1;
		} else {
			neededKb += kb;
		}
	}
	const fits =
		freeKb === null || !Number.isFinite(freeKb) ? null : neededKb < freeKb;
	return { neededKb, unknown, fits };
}

// A file's length in seconds as the browser reads it, or null if it can't
// (not decodable here, or no answer within timeoutMs)
export function audioDuration(
	file: File,
	timeoutMs = 5000,
): Promise<number | null> {
	return new Promise((resolve) => {
		let url: string;
		try {
			url = URL.createObjectURL(file);
		} catch {
			resolve(null);
			return;
		}
		const audio = new Audio();
		const done = (duration: number | null) => {
			clearTimeout(timer);
			audio.removeAttribute("src");
			URL.revokeObjectURL(url);
			resolve(duration);
		};
		const timer = setTimeout(() => done(null), timeoutMs);
		audio.preload = "metadata";
		audio.addEventListener("loadedmetadata", () =>
			done(Number.isFinite(audio.duration) ? audio.duration : null),
		);
		audio.addEventListener("error", () => done(null));
		audio.src = url;
	});
}
