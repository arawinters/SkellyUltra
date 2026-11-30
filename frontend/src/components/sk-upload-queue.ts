import { css, html, LitElement, nothing } from "lit";
import { property } from "lit/decorators.js";
import type { TransferState } from "../api/types";
import {
	type QueueItem,
	type QueueSnapshot,
	queueCounts,
} from "../api/upload-queue";
import { strings } from "../strings";
import { sharedStyles } from "../styles";

// Fired with sk-queue-retry: one file's id, or none for every failed and
// cancelled file
export interface QueueRetryDetail {
	id?: number;
}

// The files of a batch being sent to the Skelly: each file's status, how
// far the batch is ("Sending file 3 of 7"), and buttons to cancel the rest,
// retry failed files and dismiss the list once the batch is done. It fires
// sk-queue-cancel, sk-queue-retry and sk-queue-dismiss; the panel calls the
// queue. The file being transferred shows the transfer's progress.
export class SkUploadQueue extends LitElement {
	@property({ attribute: false }) snapshot?: QueueSnapshot;
	@property({ attribute: false }) transfer?: TransferState;
	// Why files can't be retried right now (e.g. another send is running)
	@property({ attribute: false }) retryBlocked?: string;

	static styles = [
		sharedStyles,
		css`
			:host {
				display: block;
			}

			section {
				margin: 8px 0;
				padding: 8px 12px;
				border: 1px solid var(--divider-color);
				border-radius: 8px;
			}

			.head {
				display: flex;
				flex-wrap: wrap;
				align-items: center;
				gap: 8px;
			}

			.title {
				flex: 1;
				min-width: 0;
				font-weight: 500;
			}

			.note {
				margin: 4px 0 0;
				font-size: 12px;
			}

			ol {
				margin: 8px 0 0;
				padding: 0;
				list-style: none;
			}

			li {
				display: flex;
				align-items: center;
				gap: 8px;
				padding: 4px 0;
				font-size: 14px;
				border-top: 1px solid var(--divider-color);
			}

			.name {
				flex: 1;
				min-width: 0;
				overflow: hidden;
				text-overflow: ellipsis;
				white-space: nowrap;
			}

			.state {
				font-size: 12px;
				text-align: right;
			}

			.state.failed,
			.error {
				color: var(--error-color, #db4437);
			}

			.state.done {
				color: var(--success-color, #43a047);
			}

			.error {
				flex-basis: 100%;
				font-size: 12px;
				word-break: break-word;
			}

			li.failed {
				flex-wrap: wrap;
			}

			.track {
				width: 80px;
				height: 6px;
				border-radius: 3px;
				background: var(--secondary-background-color, #e0e0e0);
				overflow: hidden;
			}

			.fill {
				height: 100%;
				background: var(--primary-color);
				transition: width 0.3s;
			}

			button {
				font: inherit;
				font-size: 13px;
				color: var(--primary-color);
				background: transparent;
				border: 1px solid var(--divider-color);
				border-radius: 4px;
				padding: 4px 10px;
				cursor: pointer;
			}

			button:disabled {
				color: var(--disabled-text-color, #999);
				cursor: default;
			}
		`,
	];

	protected render() {
		const snapshot = this.snapshot;
		if (!snapshot?.items.length) {
			return nothing;
		}
		const counts = queueCounts(snapshot);
		const retryable = counts.failed + counts.cancelled;
		const canRetry =
			!snapshot.stopping && this.retryBlocked === undefined && retryable > 0;
		return html`
			<section aria-label=${strings.queueStarting(counts.total)}>
				<div class="head">
					<span class="title" role="status">${this._title(snapshot)}</span>
					${
						snapshot.running
							? html`<button
									class="cancel"
									?disabled=${snapshot.stopping}
									@click=${this._cancel}
								>
									${strings.queueCancel}
								</button>`
							: nothing
					}
					${
						retryable > 1 || (!snapshot.running && retryable > 0)
							? html`<button
									class="retry-all"
									title=${this.retryBlocked ?? strings.queueRetryAll}
									?disabled=${!canRetry}
									@click=${() => this._retry()}
								>
									${strings.queueRetryAll}
								</button>`
							: nothing
					}
					${
						snapshot.running
							? nothing
							: html`<button class="dismiss" @click=${this._dismiss}>
									${strings.queueDismiss}
								</button>`
					}
				</div>
				${
					snapshot.running
						? html`<p class="note secondary">${strings.queueNote}</p>`
						: nothing
				}
				${
					snapshot.orderError
						? html`<p class="note error" role="alert">
								${strings.queueOrderFailed(snapshot.orderError)}
							</p>`
						: nothing
				}
				<ol>
					${snapshot.items.map((item) => this._renderItem(item, canRetry))}
				</ol>
			</section>
		`;
	}

	private _title(snapshot: QueueSnapshot): string {
		const counts = queueCounts(snapshot);
		if (snapshot.running) {
			if (snapshot.stopping) {
				return strings.queueStopping;
			}
			return counts.current === null
				? strings.queueStarting(counts.total)
				: strings.queueSending(counts.current, counts.total);
		}
		return [
			strings.queueSent(counts.done, counts.total),
			counts.failed ? strings.queueFailedCount(counts.failed) : "",
			counts.cancelled ? strings.queueCancelledCount(counts.cancelled) : "",
		]
			.filter(Boolean)
			.join(", ");
	}

	private _renderItem(item: QueueItem, canRetry: boolean) {
		const status = strings.queueStatus[item.status];
		return html`<li class=${item.status} data-id=${item.id}>
			<span class="name" title=${item.file.name}>${item.filename}</span>
			${item.status === "uploading" ? this._renderProgress(item) : nothing}
			<span class="state ${item.status}">
				${
					item.status === "done" && item.added === false
						? `${status} (${strings.queueReplaced})`
						: status
				}
			</span>
			${
				item.status === "failed" || item.status === "cancelled"
					? html`<button
							class="retry"
							title=${this.retryBlocked ?? strings.queueRetry}
							?disabled=${!canRetry}
							@click=${() => this._retry(item.id)}
						>
							${strings.queueRetry}
						</button>`
					: nothing
			}
			${item.error ? html`<span class="error">${item.error}</span>` : nothing}
		</li>`;
	}

	// The transfer's progress, once the backend reports this file
	private _renderProgress(item: QueueItem) {
		const transfer = this.transfer;
		if (!transfer?.in_progress || transfer.filename !== item.filename) {
			return nothing;
		}
		const progress = Math.max(0, Math.min(100, Math.round(transfer.progress)));
		return html`<span
				class="track"
				role="progressbar"
				aria-label=${strings.transferSending(item.filename)}
				aria-valuemin="0"
				aria-valuemax="100"
				aria-valuenow=${progress}
				><span class="fill" style="width: ${progress}%"></span></span
			><span class="num secondary">${progress}%</span>`;
	}

	private _cancel() {
		this.dispatchEvent(
			new CustomEvent("sk-queue-cancel", { bubbles: true, composed: true }),
		);
	}

	private _retry(id?: number) {
		this.dispatchEvent(
			new CustomEvent<QueueRetryDetail>("sk-queue-retry", {
				detail: { id },
				bubbles: true,
				composed: true,
			}),
		);
	}

	private _dismiss() {
		this.dispatchEvent(
			new CustomEvent("sk-queue-dismiss", { bubbles: true, composed: true }),
		);
	}
}
