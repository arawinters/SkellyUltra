import { css, html, LitElement, nothing } from "lit";
import { property, query, state } from "lit/decorators.js";
import { live } from "lit/directives/live.js";
import { errorMessage } from "../api/actions";
import {
	audioDuration,
	type BatchEntry,
	batchEntry,
	batchSpace,
	type EntryProblem,
	entryProblems,
	filesAfter,
	MAX_FILES,
	replacesFile,
	uploadKbps,
} from "../api/batch";
import {
	EXTENSION,
	filenameOf,
	filenameProblem,
	httpUrl,
	isHttpUrl,
	nameLength,
	suggestStem,
	urlFileName,
} from "../api/filename";
import { formatFree } from "../api/files";
import {
	MAX_UPLOAD_BYTES,
	type MediaItem,
	UploadError,
	type UploadProblem,
	uploadMedia,
	uploadProblem,
} from "../api/media";
import { messageStem, type TtsSpeech } from "../api/tts";
import type {
	DeviceProfile,
	FileEntry,
	JawInfo,
	JawSettings,
	TransferSettings,
} from "../api/types";
import type { HomeAssistant } from "../ha-types";
import { strings } from "../strings";
import { largeDialogWidth, sharedStyles } from "../styles";
import { defaultJaw, jawStyles, renderJawFields } from "./jaw-fields";
import type { MediaPickDetail } from "./sk-media-browser";
import type { SkTtsForm, TtsChangeDetail } from "./sk-tts-form";

// What to send to the Skelly and the name to store it under: a file_path
// for send_file, or speech for send_file_from_tts. jaw: how to build its
// mouth movement (left out on firmware without jaw data)
export type SendRequest = { filename: string; jaw?: JawSettings } & (
	| { filePath: string; speech?: undefined }
	| { speech: TtsSpeech; filePath?: undefined }
);

// Starts sending; the dialog is closed by then. Progress and the result are
// the panel's business.
export type SendHandler = (request: SendRequest) => void;

// Several files picked in the Upload tab, with their names on the Skelly
// (.mp3 included). The panel queues them, uploads each to Home Assistant
// and sends them one after another; the dialog is closed by then. jaw
// applies to every file (left out on firmware without jaw data).
export type BatchSendHandler = (
	files: { file: File; filename: string }[],
	jaw?: JawSettings,
) => void;

// Reads a picked file's length in seconds (null if it can't), for the free
// space check
export type DurationReader = (file: File) => Promise<number | null>;

export type AddFileTab = "upload" | "tts" | "media" | "url";

const formatSize = (bytes: number): string =>
	bytes < 1024 * 1024
		? `${Math.max(1, Math.round(bytes / 1024))} KB`
		: `${(bytes / (1024 * 1024)).toFixed(1)} MB`;

// What a refused or failed upload to Home Assistant says
export function uploadFailure(err: unknown): string {
	if (err instanceof UploadError) {
		if (err.status === 401 || err.status === 403) {
			return strings.uploadFailed(strings.uploadNotAllowed);
		}
		if (err.status === 400) {
			return strings.uploadFailed(strings.uploadRefused);
		}
		if (err.status === 413) {
			return strings.uploadFailed(strings.uploadTooLarge);
		}
	}
	return strings.uploadFailed(errorMessage(err));
}

const uploadMessage = (problem: UploadProblem): string =>
	problem === "type"
		? strings.uploadType
		: problem === "name"
			? strings.uploadName
			: strings.uploadSize(formatSize(MAX_UPLOAD_BYTES));

// Picks a new file for the Skelly, from an upload, HA's media library or a
// URL, with the name to store it under, in a native modal <dialog>. Send
// uploads the file first if needed, then calls `send` and closes.
//
// The Upload tab also takes several files at once (picked or dropped). Each
// gets a name from its filename, which can be changed; the whole batch is
// checked against the Skelly's file limit and free space before Send, which
// hands the files to `sendBatch` and closes.
export class SkAddFileDialog extends LitElement {
	@property({ attribute: false }) hass?: HomeAssistant;
	@property({ attribute: false }) profile?: DeviceProfile;
	// The Skelly's files, to warn before replacing one
	@property({ attribute: false }) files: FileEntry[] = [];
	// Media source ID of the upload folder; null if HA has none
	@property({ attribute: false }) uploadTarget?: string | null;
	// Why sending isn't possible right now (e.g. a transfer is running)
	@property({ attribute: false }) readOnlyReason?: string;
	@property({ attribute: false }) send?: SendHandler;
	@property({ attribute: false }) sendBatch?: BatchSendHandler;
	// The Skelly's free space in KB (null if unknown), for a batch
	@property({ attribute: false }) freeKb: number | null = null;
	// Reads a picked file's length; replaced in tests
	@property({ attribute: false }) readDuration: DurationReader = audioDuration;
	// The Skelly's chunk size and bitrate overrides, changed right here
	@property({ attribute: false }) transferSettings?: TransferSettings;
	// The Skelly's jaw data support; no Mouth movement fields without it
	@property({ attribute: false }) jaw?: JawInfo;

	@state() private _tab: AddFileTab = "media";
	@state() private _stem = "";
	// The stem last filled in from a source; replaced by the next source's
	// unless the user changed it
	@state() private _suggested = "";
	@state() private _file?: File;
	// Several files picked at once; empty with one file (_file) or none
	@state() private _batch: BatchEntry[] = [];
	@state() private _url = "";
	@state() private _media?: MediaItem;
	@state() private _tts: TtsChangeDetail = { message: "" };
	@state() private _uploading = false;
	@state() private _error?: string;
	@state() private _dragOver = false;
	private _abort?: AbortController;

	// The mouth movement settings picked; undefined: the defaults
	@state() private _jaw?: JawSettings;

	@query("dialog") private _dialog?: HTMLDialogElement;

	static styles = [
		sharedStyles,
		jawStyles,
		css`
			/* The settings boxes side by side when there's room */
			.settings {
				display: grid;
				grid-template-columns: minmax(0, 1fr);
				column-gap: 16px;
				align-items: start;
			}

			@media (min-width: 900px) {
				.settings.two {
					grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
				}
			}

			fieldset.jaw {
				margin: 16px 0 0;
				padding: 8px 12px 12px;
				border: 1px solid var(--divider-color);
				border-radius: 8px;
			}

			fieldset.jaw legend {
				padding: 0 4px;
				font-weight: 500;
			}

			dialog {
				box-sizing: border-box;
				width: ${largeDialogWidth};
				max-height: calc(100vh - 32px);
				padding: 0;
				border: none;
				border-radius: var(--ha-dialog-border-radius, 12px);
				color: var(--primary-text-color);
				background: var(--card-background-color, #fff);
				box-shadow: 0 4px 16px rgba(0, 0, 0, 0.4);
			}

			dialog[open] {
				display: flex;
				flex-direction: column;
			}

			dialog::backdrop {
				background: rgba(0, 0, 0, 0.4);
			}

			/* Full screen on phones, like HA's own dialogs */
			@media (max-width: 450px), (max-height: 500px) {
				dialog {
					width: 100vw;
					max-width: 100vw;
					height: 100%;
					max-height: 100%;
					margin: 0;
					border-radius: 0;
				}
			}

			header {
				padding: 20px 24px 0;
			}

			h2 {
				margin: 0;
				font-size: 20px;
				font-weight: 500;
			}

			[role="tablist"] {
				display: flex;
				gap: 4px;
				margin-top: 12px;
				border-bottom: 1px solid var(--divider-color);
			}

			[role="tab"] {
				font: inherit;
				font-size: 14px;
				font-weight: 500;
				color: var(--secondary-text-color);
				background: transparent;
				border: none;
				border-bottom: 2px solid transparent;
				padding: 8px 12px;
				cursor: pointer;
			}

			[role="tab"][aria-selected="true"] {
				color: var(--primary-color);
				border-bottom-color: var(--primary-color);
			}

			.body {
				flex: 1;
				overflow: auto;
				padding: 16px 24px 8px;
			}

			label.field {
				display: block;
				margin: 16px 0 4px;
				font-size: 14px;
				font-weight: 500;
				color: var(--secondary-text-color);
			}

			.name {
				display: flex;
				align-items: center;
				gap: 4px;
			}

			input[type="text"],
			input[type="url"] {
				box-sizing: border-box;
				flex: 1;
				width: 100%;
				min-width: 0;
				font: inherit;
				font-size: 16px;
				color: var(--primary-text-color);
				background: var(--card-background-color, #fff);
				border: 1px solid var(--divider-color);
				border-radius: 4px;
				padding: 8px;
			}

			input[aria-invalid="true"] {
				border-color: var(--error-color, #db4437);
			}

			.hint {
				display: flex;
				gap: 8px;
				margin-top: 4px;
				font-size: 12px;
				color: var(--secondary-text-color);
			}

			.hint .text {
				flex: 1;
			}

			.hint .counter {
				font-variant-numeric: tabular-nums;
			}

			.problem,
			.error {
				color: var(--error-color, #db4437);
			}

			.warning {
				color: var(--warning-color, #ffa600);
			}

			.notice {
				margin: 8px 0;
				font-size: 14px;
			}

			.drop {
				display: flex;
				flex-direction: column;
				align-items: center;
				justify-content: center;
				gap: 8px;
				min-height: 120px;
				padding: 16px;
				text-align: center;
				border: 2px dashed var(--divider-color);
				border-radius: 8px;
				cursor: pointer;
			}

			.drop.over {
				border-color: var(--primary-color);
				background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.08);
			}

			.drop input {
				position: absolute;
				width: 1px;
				height: 1px;
				opacity: 0;
			}

			.drop:focus-within {
				outline: 2px solid var(--primary-color);
				outline-offset: 2px;
			}

			ol.batch {
				margin: 12px 0 0;
				padding: 0;
				list-style: none;
			}

			ol.batch li {
				padding: 8px 0;
				border-bottom: 1px solid var(--divider-color);
			}

			button.remove {
				display: inline-flex;
				color: var(--secondary-text-color);
				background: transparent;
				border: none;
				border-radius: 50%;
				padding: 4px;
				cursor: pointer;
				--mdc-icon-size: 20px;
			}

			button.remove:hover {
				background: var(--secondary-background-color);
			}

			.chosen {

				font-weight: 500;
				word-break: break-word;
			}

			footer {
				display: flex;
				align-items: center;
				justify-content: flex-end;
				gap: 8px;
				padding: 12px 24px 16px;
				border-top: 1px solid var(--divider-color);
			}

			footer .reason {
				flex: 1;
				font-size: 12px;
				color: var(--secondary-text-color);
			}

			footer button {
				font: inherit;
				font-size: 14px;
				font-weight: 500;
				color: var(--primary-color);
				background: transparent;
				border: none;
				border-radius: 4px;
				padding: 8px 12px;
				cursor: pointer;
			}

			footer button:hover:not(:disabled) {
				background: var(--secondary-background-color);
			}

			footer button.send {
				color: var(--text-primary-color, #fff);
				background: var(--primary-color);
			}

			footer button:disabled {
				color: var(--disabled-text-color, #999);
				background: transparent;
				cursor: default;
			}
		`,
	];

	// Upload is for admins only: HA's upload API requires it
	private get _canUpload(): boolean {
		return this.hass?.user?.is_admin === true;
	}

	private get _tabs(): AddFileTab[] {
		return this._canUpload
			? ["upload", "tts", "media", "url"]
			: ["tts", "media", "url"];
	}

	// Opens the dialog with nothing picked yet
	async open(): Promise<void> {
		this._abort?.abort();
		this._tab = this._canUpload && this.uploadTarget ? "upload" : "media";
		this._stem = "";
		this._suggested = "";
		this._file = undefined;
		this._batch = [];
		this._url = "";
		this._media = undefined;
		this._tts = { message: "" };
		this._ttsForm?.reset();
		this._uploading = false;
		this._error = undefined;
		this._dragOver = false;
		this._jaw = undefined; // the defaults
		await this.updateComplete;
		if (this._dialog && !this._dialog.open) {
			this._dialog.showModal();
		}
	}

	get isOpen(): boolean {
		return this._dialog?.open ?? false;
	}

	private get _ttsForm(): SkTtsForm | null {
		return this.renderRoot.querySelector<SkTtsForm>("sk-tts-form");
	}

	close(): void {
		// An upload still running is called off
		this._abort?.abort();
		this._ttsForm?.stopPreview();
		this._abort = undefined;
		if (this._dialog?.open) {
			this._dialog.close();
		}
	}

	protected render() {
		return html`
			<dialog aria-labelledby="title" @close=${this._onClose}>
				${this._renderContent()}
			</dialog>
		`;
	}

	private _renderContent() {
		const profile = this.profile;
		if (!profile) {
			return nothing;
		}
		const tabs = this._tabs;
		const tab = tabs.includes(this._tab) ? this._tab : tabs[0];
		const blocked = this._blockedReason(profile, tab);
		return html`
			<header>
				<h2 id="title">${strings.addDialogTitle}</h2>
				<div role="tablist">
					${tabs.map(
						(t) => html`<button
							role="tab"
							id="tab-${t}"
							aria-selected=${t === tab ? "true" : "false"}
							aria-controls="panel"
							?disabled=${this._uploading}
							@click=${() => this._selectTab(t)}
						>
							${this._tabLabel(t)}
						</button>`,
					)}
				</div>
			</header>
			<div class="body" id="panel" role="tabpanel" aria-labelledby="tab-${tab}">
				<sk-tts-form
					.hass=${this.hass}
					?hidden=${tab !== "tts"}
					?active=${tab === "tts"}
					?disabled=${this.readOnlyReason !== undefined}
					@sk-tts-change=${this._onTtsChange}
				></sk-tts-form>
				${this._renderSource(tab)}
				${
					tab === "upload" && this._batch.length
						? this._renderBatch(profile)
						: this._renderName(profile)
				}
				<div class="settings ${this._sendJaw ? "two" : ""}">
					${this._renderJaw()}
					<sk-transfer-settings
						.hass=${this.hass}
						.settings=${this.transferSettings}
						?disabled=${this._uploading}
					></sk-transfer-settings>
				</div>
				${
					this._error
						? html`<p class="notice error" role="alert">${this._error}</p>`
						: nothing
				}
			</div>
			<footer>
				<span class="reason">${this._uploading ? strings.uploading : (this.readOnlyReason ?? "")}</span>
				<button class="cancel" @click=${this.close}>${strings.cancel}</button>
				<button
					class="send"
					title=${blocked ?? strings.send}
					?disabled=${blocked !== undefined}
					@click=${() => this._send(tab)}
				>
					${
						this._uploading
							? strings.uploading
							: tab === "upload" && this._batch.length
								? strings.sendMany(this._batch.length)
								: strings.send
					}
				</button>
			</footer>
		`;
	}

	private _tabLabel(tab: AddFileTab): string {
		return tab === "upload"
			? strings.tabUpload
			: tab === "tts"
				? strings.tabTts
				: tab === "media"
					? strings.tabMedia
					: strings.tabUrl;
	}

	private _renderSource(tab: AddFileTab) {
		if (tab === "upload") {
			return this._renderUpload();
		}
		if (tab === "tts") {
			return nothing; // Always there, hidden on other tabs
		}
		if (tab === "media") {
			return html`<sk-media-browser
				.hass=${this.hass}
				.selected=${this._media?.media_content_id}
				@sk-media-pick=${this._onMediaPick}
			></sk-media-browser>`;
		}
		const invalid = this._url.trim() !== "" && !isHttpUrl(this._url);
		return html`
			<label class="field" for="url">${strings.urlLabel}</label>
			<input
				id="url"
				type="url"
				inputmode="url"
				autocomplete="off"
				placeholder="https://"
				aria-invalid=${invalid ? "true" : "false"}
				aria-describedby="url-hint"
				.value=${live(this._url)}
				@input=${this._onUrlInput}
			/>
			<div class="hint" id="url-hint">
				<span class="text problem">${invalid ? strings.urlInvalid : ""}</span>
			</div>
		`;
	}

	private _renderUpload() {
		if (!this.uploadTarget) {
			return html`<p class="notice warning">${strings.uploadNoFolder}</p>`;
		}
		const file = this._file;
		const problem = file ? uploadProblem(file) : undefined;
		return html`
			<label
				class="drop ${this._dragOver ? "over" : ""}"
				@dragover=${this._onDragOver}
				@dragleave=${this._onDragLeave}
				@drop=${this._onDrop}
			>
				<ha-icon icon="mdi:upload"></ha-icon>
				<span>${strings.uploadChoose}</span>
				${
					file
						? html`<span class="chosen">
								${strings.uploadChosen(file.name, formatSize(file.size))}
							</span>`
						: this._batch.length
							? html`<span class="chosen">
									${strings.batchChosen(this._batch.length)}
								</span>`
							: nothing
				}
				<input
					type="file"
					accept="audio/*"
					multiple
					?disabled=${this._uploading}
					@change=${this._onFileInput}
				/>
			</label>
			${
				problem
					? html`<p class="notice problem" role="alert">
							${uploadMessage(problem)}
						</p>`
					: html`<p class="notice secondary">${strings.uploadSaved}</p>`
			}
		`;
	}

	private _renderName(profile: DeviceProfile) {
		const max = profile.max_filename_length;
		const name = filenameOf(this._stem);
		const problem =
			this._stem === "" ? undefined : filenameProblem(this._stem, max);
		const replaces =
			problem === undefined &&
			this._stem !== "" &&
			this.files.some((f) => f.name === name);
		const message =
			problem === "slash"
				? strings.filenameSlash
				: problem === "long"
					? strings.filenameLong(max)
					: problem === "empty"
						? strings.filenameEmpty
						: replaces
							? strings.filenameReplaces
							: "";
		return html`
			<label class="field" for="name">${strings.filenameLabel}</label>
			<div class="name">
				<input
					id="name"
					type="text"
					autocomplete="off"
					spellcheck="false"
					aria-invalid=${problem ? "true" : "false"}
					aria-describedby="name-hint"
					.value=${live(this._stem)}
					?disabled=${this._uploading}
					@input=${this._onNameInput}
				/>
				<span aria-hidden="true">${EXTENSION}</span>
			</div>
			<div class="hint" id="name-hint">
				<span class="text ${problem ? "problem" : replaces ? "warning" : ""}"
					>${message}</span
				>
				<span class="counter">${nameLength(name)} / ${max}</span>
			</div>
		`;
	}

	// The list of picked files: a name each, what's wrong with it or that it
	// replaces a file, and below it the file count and space the batch needs
	private _renderBatch(profile: DeviceProfile) {
		const max = profile.max_filename_length;
		const problems = entryProblems(this._batch, max);
		const after = filesAfter(this._batch, this.files);
		const space = this._batchSpace();
		const free = formatFree(this.freeKb);
		return html`
			<ol class="batch">
				${this._batch.map((entry, i) => {
					const problem = problems[i];
					const replaces = !problem && replacesFile(entry, this.files);
					const name = filenameOf(entry.stem);
					return html`<li>
						<div class="name">
							<input
								type="text"
								class="stem"
								autocomplete="off"
								spellcheck="false"
								aria-label=${strings.filenameLabel}
								aria-invalid=${problem ? "true" : "false"}
								.value=${live(entry.stem)}
								?disabled=${this._uploading}
								@input=${(ev: Event) => this._onBatchName(i, ev)}
							/>
							<span aria-hidden="true">${EXTENSION}</span>
							<button
								class="remove"
								title=${strings.batchRemove(entry.file.name)}
								aria-label=${strings.batchRemove(entry.file.name)}
								@click=${() => this._removeFromBatch(i)}
							>
								<ha-icon icon="mdi:close"></ha-icon>
							</button>
						</div>
						<div class="hint">
							<span class="text ${problem ? "problem" : replaces ? "warning" : ""}">
								${
									problem
										? this._entryMessage(problem, max)
										: replaces
											? strings.filenameReplaces
											: strings.uploadChosen(
													entry.file.name,
													formatSize(entry.file.size),
												)
								}
							</span>
							<span class="counter">${nameLength(name)} / ${max}</span>
						</div>
					</li>`;
				})}
			</ol>
			${
				after > MAX_FILES
					? html`<p class="notice problem" role="alert">
							${strings.batchTooMany(after, MAX_FILES)}
						</p>`
					: nothing
			}
			${
				free === null
					? nothing
					: html`<p
							class="notice ${space.fits === false ? "problem" : "secondary"}"
							role=${space.fits === false ? "alert" : nothing}
						>
							${
								space.fits === false
									? strings.batchNoSpace(formatFree(space.neededKb) ?? "", free)
									: strings.batchSpace(formatFree(space.neededKb) ?? "", free)
							}
							${space.unknown ? strings.batchSpaceUnknown(space.unknown) : ""}
						</p>`
			}
			<p class="notice secondary">${strings.uploadSaved}</p>
		`;
	}

	private _entryMessage(problem: EntryProblem, max: number): string {
		switch (problem) {
			case "type":
			case "size":
			case "name":
				return uploadMessage(problem);
			case "slash":
				return strings.filenameSlash;
			case "long":
				return strings.filenameLong(max);
			case "empty":
				return strings.filenameEmpty;
			case "duplicate":
				return strings.batchDuplicate;
		}
	}

	// Files still being read count as unknown
	private _batchSpace() {
		const entries = this._batch.map((e) =>
			e.duration === undefined ? { ...e, duration: null } : e,
		);
		return batchSpace(entries, uploadKbps(this.transferSettings), this.freeKb);
	}

	// Why the batch can't be sent, or undefined if it can
	private _batchBlockedReason(profile: DeviceProfile): string | undefined {
		if (
			entryProblems(this._batch, profile.max_filename_length).some(
				(p) => p !== undefined,
			)
		) {
			return strings.batchFix;
		}
		const after = filesAfter(this._batch, this.files);
		if (after > MAX_FILES) {
			return strings.batchTooMany(after, MAX_FILES);
		}
		if (this._batch.some((e) => e.duration === undefined)) {
			return strings.batchReading;
		}
		const space = this._batchSpace();
		const free = formatFree(this.freeKb);
		if (space.fits === false && free !== null) {
			return strings.batchNoSpace(formatFree(space.neededKb) ?? "", free);
		}
		return undefined;
	}

	private _onBatchName(index: number, ev: Event) {
		const stem = (ev.target as HTMLInputElement).value;
		this._batch = this._batch.map((e, i) => (i === index ? { ...e, stem } : e));
	}

	private _removeFromBatch(index: number) {
		this._batch = this._batch.filter((_, i) => i !== index);
	}

	// Why Send can't be pressed, or undefined if it can

	private _blockedReason(
		profile: DeviceProfile,
		tab: AddFileTab,
	): string | undefined {
		if (this._uploading) {
			return strings.uploading;
		}
		if (this.readOnlyReason) {
			return this.readOnlyReason;
		}
		if (tab === "upload") {
			if (!this.uploadTarget) {
				return strings.uploadNoFolder;
			}
			if (this._batch.length) {
				return this._batchBlockedReason(profile);
			}
			if (!this._file) {
				return strings.uploadChoose;
			}
			const problem = uploadProblem(this._file);
			if (problem) {
				return uploadMessage(problem);
			}
		} else if (tab === "tts") {
			if (!this._tts.speech) {
				return this._tts.problem ?? strings.ttsNoMessage;
			}
		} else if (tab === "media") {
			if (!this._media) {
				return strings.mediaPick;
			}
		} else if (!isHttpUrl(this._url)) {
			return strings.urlInvalid;
		}
		const problem = filenameProblem(this._stem, profile.max_filename_length);
		if (problem) {
			return problem === "slash"
				? strings.filenameSlash
				: problem === "long"
					? strings.filenameLong(profile.max_filename_length)
					: strings.filenameEmpty;
		}
		return undefined;
	}

	private _selectTab(tab: AddFileTab) {
		if (tab !== "tts") {
			this._ttsForm?.pausePreview();
		}
		this._tab = tab;
		this._error = undefined;
		// The name follows the source of the tab now shown
		const source =
			tab === "upload"
				? this._file?.name
				: tab === "media"
					? this._media?.title
					: tab === "url"
						? urlFileName(this._url)
						: undefined;
		if (tab === "tts") {
			this._suggestStem(this._ttsStem());
		} else {
			this._suggest(source ?? "");
		}
	}

	// The backend's name for a message without letters or digits, too
	private _ttsStem(): string {
		const max = this.profile?.max_filename_length ?? 0;
		return this._tts.message.trim()
			? messageStem(this._tts.message, max) || "tts"
			: "";
	}

	// Fills in a name from the source's, unless the user typed their own
	private _suggest(sourceName: string) {
		const max = this.profile?.max_filename_length ?? 0;
		this._suggestStem(suggestStem(sourceName, max));
	}

	private _suggestStem(stem: string) {
		if (this._stem === this._suggested) {
			this._stem = stem;
		}
		this._suggested = stem;
	}

	private _onNameInput(ev: Event) {
		this._stem = (ev.target as HTMLInputElement).value;
	}

	private _onUrlInput(ev: Event) {
		this._url = (ev.target as HTMLInputElement).value;
		this._error = undefined;
		this._suggest(isHttpUrl(this._url) ? urlFileName(this._url) : "");
	}

	private _onTtsChange(ev: CustomEvent<TtsChangeDetail>) {
		this._tts = ev.detail;
		this._error = undefined;
		if (this._tab === "tts") {
			this._suggestStem(this._ttsStem());
		}
	}

	private _onMediaPick(ev: CustomEvent<MediaPickDetail>) {
		this._media = ev.detail.item;
		this._error = undefined;
		this._suggest(ev.detail.item.title);
	}

	private _onFileInput(ev: Event) {
		const input = ev.target as HTMLInputElement;
		this._pickFiles([...(input.files ?? [])]);
		// The same file can be picked again after a failed upload
		input.value = "";
	}

	// One file is named in the name field; several get a list, with a name
	// each. Picking again replaces what was picked.
	private _pickFiles(files: File[]) {
		if (files.length === 1) {
			this._batch = [];
			this._pickFile(files[0]);
		} else if (files.length > 1) {
			const max = this.profile?.max_filename_length ?? 0;
			this._file = undefined;
			this._error = undefined;
			this._batch = files.map((file) => batchEntry(file, max));
			this._suggest("");
			this._readDurations(this._batch);
		}
	}

	// Reads each picked file's length, for the free space check
	private _readDurations(entries: BatchEntry[]) {
		for (const entry of entries) {
			void this.readDuration(entry.file)
				.catch(() => null)
				.then((duration) => {
					this._batch = this._batch.map((e) =>
						e.file === entry.file ? { ...e, duration } : e,
					);
				});
		}
	}

	private _pickFile(file: File) {
		this._file = file;
		this._error = undefined;
		this._suggest(file.name);
	}

	private _onDragOver(ev: DragEvent) {
		if (!this._uploading && ev.dataTransfer?.types.includes("Files")) {
			ev.preventDefault();
			this._dragOver = true;
		}
	}

	private _onDragLeave() {
		this._dragOver = false;
	}

	private _onDrop(ev: DragEvent) {
		ev.preventDefault();
		this._dragOver = false;
		if (!this._uploading) {
			this._pickFiles([...(ev.dataTransfer?.files ?? [])]);
		}
	}

	// The mouth movement settings for what's sent, on firmware with jaw data
	private _renderJaw() {
		const info = this.jaw;
		const jaw = this._sendJaw;
		if (!info || !jaw) {
			return nothing;
		}
		return html`
			<fieldset class="jaw">
				<legend>${strings.jawTitle}</legend>
				${renderJawFields(info, jaw, this._uploading, (value) => {
					this._jaw = value;
				})}
			</fieldset>
		`;
	}

	// The jaw settings to send with, or undefined without jaw data
	private get _sendJaw(): JawSettings | undefined {
		if (!this.jaw?.supported) {
			return undefined;
		}
		return this._jaw ?? defaultJaw(this.jaw);
	}

	private async _send(tab: AddFileTab) {
		const profile = this.profile;
		if (!profile || this._blockedReason(profile, tab) !== undefined) {
			return;
		}
		const filename = filenameOf(this._stem);
		const jaw = this._sendJaw;
		if (tab === "tts") {
			const speech = this._tts.speech;
			if (speech) {
				this.send?.({ speech, filename, jaw });
				this.close();
			}
			return;
		}
		let filePath: string;
		if (tab === "upload" && this._batch.length) {
			this.sendBatch?.(
				this._batch.map((entry) => ({
					file: entry.file,
					filename: filenameOf(entry.stem),
				})),
				jaw,
			);
			this.close();
			return;
		}
		if (tab === "upload") {
			const hass = this.hass;
			const folder = this.uploadTarget;
			const file = this._file;
			if (!hass || !folder || !file) {
				return;
			}
			const abort = new AbortController();
			this._abort = abort;
			this._uploading = true;
			this._error = undefined;
			try {
				filePath = await uploadMedia(hass, folder, file, abort.signal);
			} catch (err) {
				if (!abort.signal.aborted) {
					this._error = uploadFailure(err);
				}
				return;
			} finally {
				if (this._abort === abort) {
					this._abort = undefined;
					this._uploading = false;
				}
			}
			if (abort.signal.aborted || !this.isOpen) {
				return;
			}
		} else if (tab === "media") {
			if (!this._media) {
				return;
			}
			filePath = this._media.media_content_id;
		} else {
			const url = httpUrl(this._url);
			if (!url) {
				return;
			}
			filePath = url;
		}
		this.send?.({ filePath, filename, jaw });
		this.close();
	}

	// Escape or close(): an upload still running is called off
	private _onClose() {
		this._abort?.abort();
		this._ttsForm?.stopPreview();
		this._abort = undefined;
		this._uploading = false;
		this.requestUpdate();
	}

	disconnectedCallback(): void {
		super.disconnectedCallback();
		this.close();
	}
}
