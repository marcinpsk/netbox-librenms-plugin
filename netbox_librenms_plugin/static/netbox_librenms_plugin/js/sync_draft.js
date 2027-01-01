/**
 * The navigation scheduler of the LibreNMS sync page, and the writer of the server-side selection draft.
 *
 * Every READ that changes what the sync tabs show is a navigation: a tab link, a page, sort or Per Page
 * link, Clear filters, a filter or search request, and Back or Forward. navigate() sends its READ through
 * the page's #librenms-sync-nav loader (hx-sync="this:replace"), so a newer navigation aborts an older one.
 * The filter form keeps its own htmx trigger (the search delay and queue last on the same loader). A filter takes
 * its identity at its first htmx:confirm, before htmx queues it, and a search already when the user types,
 * before its delay; so a filter that a later navigation replaced never goes, and an earlier navigation never
 * replaces it. The answer of a filter still shows while only later filters of its form came after it.
 * A response is accepted only while its navigation is the current one and no input came after it was
 * sent; a later input drops it and starts one new READ of its page URL.
 * This script is the only writer of the page's browser history, and it handles every popstate itself.
 *
 * A converted table (table[data-draft-id]) keeps its selection in the user's draft on the server. A
 * checkbox paints at once; the writer sends the new row states in one batch per 100 ms of input, each
 * write with the draft revision of the last acknowledgement. A row's choice is a write too, after which
 * the row is read again (a row READ, which is not a navigation).
 *
 * Every write states the rows that the page shows, and its answer names the number of selected rows that the
 * page does not show: the notice above the table states it. A bulk submit states what the page showed when the
 * user pressed it: the shown rows, the checked ones and that number.
 *
 * A row of a table with data-draft-requires can require other rows (data-requires), which the server selects with
 * it. The page ticks the shown ones at once, and each write states the evidence that it shows for them: this
 * approves them. The answer of the server names the shown rows that are selected, and corrects the page.
 *
 * Every element of a tab or its dialogs that posts carries data-draft-command, and that marker alone makes
 * its request a command of the writer. The value says what else the command does: "draft" names the user's
 * draft (a bulk submit claims it), "confirm" names it too but writes the signed rows of a dialog, "choice" stores
 * the choices of a dialog in the draft, "refresh" answers with new tab content, "action" does none of these. An
 * element with hx-confirm asks first: its command is admitted when the user confirms.
 * A dialog that shows the draft opens from an element with data-draft-dialog, so its request waits for the writes.
 *
 * Every operation runs in ONE queue, one at a time in admission order (see admit()): the writes, the
 * commands and the READs. So a READ never shows a state from before an operation admitted ahead of it.
 */
(function () {
    'use strict';

    const LOADER_ID = 'librenms-sync-nav';
    const PAGE_URL_HEADER = 'X-Sync-Page-Url';
    const NAVIGATION_LINKS = '#librenms-sync-tabs [data-sync-nav], #librenms-sync-tabs thead th > a[href^="?"]';
    const DRAFT_TABLE = 'table[data-draft-id]';
    const COMMAND = '[data-draft-command]';
    const DIALOG_OPENER = '[data-draft-dialog]';
    const DIALOG = '#htmx-modal';
    // What a user can change or press in a dialog. Its close buttons always work.
    const DIALOG_CONTROLS = ':is(button, input, select, textarea):enabled:not([data-bs-dismiss])';
    const DIALOG_COMMANDS = new Set(['confirm', 'choice']);
    const ROW_CHECKBOX = 'td input[type="checkbox"][name="select"]';
    const REVISION_HEADER = 'X-Draft-Revision';
    const HIDDEN_HEADER = 'X-Draft-Hidden';
    const HIDDEN_ROWS_HEADER = 'X-Draft-Hidden-Rows';
    const ROW_READ_EVENT = 'librenms:row-read';
    const ROW_STALE_EVENT = 'lnms-row-stale';
    const RESULTS_STALE_EVENT = 'lnms-results-stale';
    const NOTICE_ID = 'librenms-draft-notice';
    // The merge banner is outside the tabs, so a page READ swaps it out of band.
    const MERGE_BANNER_ID = 'librenms-merge-banner';
    const BATCH_DELAY_MS = 100;
    const CONFLICT_NOTICE_MS = 10000;
    const INPUT_LOST = 'The last input was not saved. Select again when the tab is loaded.';
    const CONFLICT = 'The selection or a selected row changed after the page showed it.';
    // The operations that write the draft with a fetch: a batch of row states, and a choice or Set Primary IP.
    const WRITES = new Set(['batch', 'write']);
    // The READs that a newer navigation replaces while they wait in the queue.
    const SUPERSEDED_READS = new Set(['navigation', 'filter', 'row']);

    let navEpoch = 0;
    let inputEpoch = 0;
    // The navigation that waits in the queue or for its READ; it shows the draft, so nothing else reads it.
    let pendingNav = null;
    // The filter form whose request is pendingNav: htmx drops a queued request of a removed form with no event.
    let pendingForm = null;
    // The filter form whose filters took every navigation epoch from first to navEpoch, or null.
    let filterRun = null;
    // The navigation epoch of each filter request, by its triggering event: htmx confirms a queued request
    // again with the same event when it sends it, and a delayed search with the input or compositionend event that started it.
    const filterEpochs = new WeakMap();
    // The page that the tabs show, and the READ that the page owes. Every READ of the current page reads the
    // browser URL, which an accepted READ writes and Back or Forward sets. A READ that fails, or that a failed
    // write drops, leaves a READ owed; only an accepted READ of the browser URL settles it. The notice shows
    // this record and holds no state of its own.
    const page = {
        // The URL of the page that the tabs show.
        shown: window.location.href,
        // null, or the READ to send again: a failed link click goes to its URL; any other READ reads the browser URL.
        owed: null,
    };
    // A transient message of the notice (a conflict, a refusal), which goes away on its own.
    let message = null;
    let messageTimer = null;
    // The navigation and input epochs at which each READ was sent, by its XMLHttpRequest.
    const reads = new WeakMap();
    // The operation that opened each dialog, by its XMLHttpRequest: what the page showed at the click.
    const dialogs = new WeakMap();
    // True while htmx swaps the answer of a page READ, which holds the whole page.
    let pageSwap = false;

    // The draft writer of this document: one writer, so its acknowledgements give the next expected revision.
    const writer = {
        // The table whose presentation the writer took its draft from.
        table: null,
        draftId: null,
        revision: null,
        // The number of selected rows that the page does not show, as the last answer of the draft gave it.
        hidden: 0,
        // The digest of these rows, as the server gave it: it differs when the rows are other ones.
        hiddenRows: '',
        urls: {},
        // The operations that wait, in admission order; see admit().
        queue: [],
        // The operation that runs now. A write or a command runs until its answer; a READ ends when it is sent.
        running: null,
        timer: null,
        // A write failed: it waits at the head of the queue for a retry, and nothing else runs.
        failed: false,
        // The draft can differ from the page (another window changed it, or an answer was lost): the page takes no
        // input, sends no command and opens no dialog until the fresh presentation, which it reads.
        stale: false,
        // The page shows a state that the server does not have (it refused a write, or a dialog changed the
        // draft), so no command goes until a fresh presentation comes; row input still goes.
        outdated: false,
        // The last choice this page sent per row, until a row READ shows the row again.
        choices: new Map(),
        // The row that the user clicked last: its draft ID and row key, or null.
        anchor: null,
    };
    // The shown dialog: the key of the row that opened it, or null, the disclosure of the click that opened it, and
    // the draft and revision that it was requested on.
    let openedDialog = { row: null, disclosure: null, version: { draftId: null, revision: null } };
    // A page READ waited when that dialog closed: its swap can remove the control that got the focus.
    let returnsFocus = false;
    // The number of times that the user left the shown page: a link click, or Back and Forward.
    let departures = 0;

    function idle() {
        return !writer.queue.length && !writer.running;
    }

    // An operation that changes the draft or NetBox: a write, or a command.
    function writes(op) {
        return WRITES.has(op.kind) || op.kind === 'command';
    }

    // The draft and the revision that the page shows now.
    function shownVersion() {
        return { draftId: writer.draftId, revision: writer.revision };
    }

    // Whether the page still shows the draft of a command or a dialog: a dialog can outlive the tab that it was opened on.
    function showsDraftOf(op) {
        return op.version.draftId === writer.draftId;
    }

    // Whether a write or a command waits or runs: then a table on the page can be older than the draft.
    function writesPending() {
        return writer.queue.some(writes) || Boolean(writer.running && writes(writer.running));
    }

    /**
     * Admit one operation at the end of the queue, and run the queue.
     *
     * The kinds: "batch" (row states), "write" (a choice or Set Primary IP), "command" (a marked element's
     * request), "navigation" (a READ of the loader), "filter" (a filter request that waits for its turn),
     * "row" (a row READ), "dialog" (the request of a dialog that shows the draft) and "turn" (flush()). The
     * supersession rules are these, and only these: a newer navigation removes the queued navigations, filters
     * and row READs (reserveNavigation()); row states join
     * only the batch at the tail of the queue (tailBatch()); a choice replaces only a choice of its row at the
     * tail (enqueue()); a failed write drops every queued operation that is not a write (failure()); a
     * refused write drops the queued dialogs and commands but a refresh, and refuses new commands until a fresh
     * presentation (refusal()); a conflict or a lost answer also drops the queued writes and refuses new input and
     * dialogs (dropDraft()).
     *
     * @param {Object} op - The operation: its kind, run(op) that calls done(op) when it ends, and drop(error).
     * @returns {void}
     */
    function admit(op) {
        // An operation that is not input tries the failed write again first, as Try again does.
        const resumes = !WRITES.has(op.kind) && writer.failed;
        writer.queue.push(op);
        if (resumes) {
            resume();
        } else {
            pump();
        }
    }

    /**
     * Start the operation at the head of the queue when nothing runs. The newest batch waits for the batch
     * time while nothing waits behind it.
     *
     * @returns {void}
     */
    function pump() {
        if (writer.running || writer.failed) return;
        const next = writer.queue[0];
        if (!next) return;
        if (next.kind === 'batch' && writer.queue.length === 1 && writer.timer !== null) return;
        writer.queue.shift();
        if (next.kind === 'batch') {
            clearTimeout(writer.timer);
            writer.timer = null;
        }
        // An operation that writes changes what the tab shows: a READ sent before it is read again after it.
        if (writes(next)) bumpInputEpoch();
        writer.running = next;
        next.run(next);
    }

    /**
     * End the running operation *op*, and start the next one after the current task: htmx ends a request
     * (and lets its element send again) only when its answer's handlers return.
     *
     * @param {Object} op - The operation that ended.
     * @returns {void}
     */
    function done(op) {
        if (writer.running !== op) return;
        writer.running = null;
        // A table that came while this operation wrote could not be taken then.
        if (writes(op)) adoptPresentation();
        queueMicrotask(pump);
    }

    function dropQueued(test, error) {
        const dropped = writer.queue.filter(test);
        writer.queue = writer.queue.filter((op) => !test(op));
        dropped.forEach((op) => op.drop?.(error));
    }

    /**
     * Wait for this page's turn in the queue: every operation admitted before has ended.
     *
     * A failed write is tried again first, and a new failure rejects: the page keeps the failure notice.
     *
     * @returns {Promise<?number>} The last acknowledged draft revision: null while the page has no draft table.
     */
    function flush() {
        return new Promise((resolve, reject) => {
            admit({
                kind: 'turn',
                run: (op) => {
                    resolve(writer.revision);
                    done(op);
                },
                drop: reject,
            });
        });
    }

    /**
     * Count one local input, so a READ sent before it cannot replace what the user did.
     *
     * @returns {void}
     */
    function bumpInputEpoch() {
        inputEpoch += 1;
    }

    /**
     * Show the sync page at *url* in the sync tabs, when its turn in the queue comes.
     *
     * @param {string} url - A URL of the sync page.
     * @param {'push'|'replace'|'none'} history - How an accepted response enters the browser history.
     * @returns {Promise<void>} Resolves when the READ is sent, or when a newer navigation or a failed write stops it.
     */
    function navigate(url, history) {
        const epoch = reserveNavigation();
        const target = new URL(url, window.location.href).href;
        return new Promise((resolve) => {
            admit({
                kind: 'navigation',
                run: (op) => {
                    document.getElementById(LOADER_ID).dispatchEvent(
                        new CustomEvent('librenms:navigate', { detail: { url: target, history, navEpoch: epoch } })
                    );
                    resolve();
                    done(op);
                },
                drop: (error) => {
                    if (error) endNavigation(epoch);
                    resolve();
                },
            });
        });
    }

    // A navigation takes its identity when the user starts it, so a later one wins also while both wait.
    function reserveNavigation(form = null) {
        navEpoch += 1;
        if (!form || filterRun?.form !== form) filterRun = form ? { form, first: navEpoch } : null;
        pendingNav = navEpoch;
        pendingForm = form;
        dropQueued((op) => SUPERSEDED_READS.has(op.kind), null);
        return navEpoch;
    }

    // htmx sends the later filters of the run after this one, so its answer can show until they come.
    function inFilterRun(read) {
        return Boolean(read.form) && filterRun?.form === read.form && read.navEpoch >= filterRun.first;
    }

    function endNavigation(epoch) {
        if (pendingNav !== epoch) return;
        pendingNav = null;
        pendingForm = null;
        // A READ that ended without an accepted answer leaves the owed READ to the notice.
        renderNotice();
    }

    function writeHistory(url, history) {
        const target = new URL(url, window.location.href).href;
        const state = { lnmsSync: true, url: target };
        // The same URL again would only add an entry that Back shows as no change.
        if (history === 'push' && target !== window.location.href) {
            window.history.pushState(state, '', target);
        } else if (history !== 'none') {
            window.history.replaceState(state, '', target);
        }
        // The tabs now show the page of the browser URL.
        page.shown = window.location.href;
        page.owed = null;
        renderNotice();
    }

    // Whether a row READ answered the row itself: one <tr> with the row's key.
    function isRowOf(html, key) {
        const body = new DOMParser().parseFromString(`<table><tbody>${html}</tbody></table>`, 'text/html').querySelector('tbody');
        const row = body?.firstElementChild;
        return body?.childElementCount === 1 && Boolean(row?.matches('tr[data-row-key]')) && row.dataset.rowKey === key;
    }

    // Whether an answer is a sync page of the server that this page shows: only its tabs are swapped, so the
    // page around them (the server selector, the cache controller) must belong to the same server.
    function isPageOfThisServer(html) {
        const tabs = new DOMParser().parseFromString(html, 'text/html').getElementById('librenms-sync-tabs');
        const shown = document.getElementById('librenms-sync-tabs');
        return tabs !== null && (tabs.dataset.serverKey ?? '') === (shown?.dataset.serverKey ?? '');
    }

    // The browser URL with the tab and the server that the page shows: the server resolves a URL without them
    // from preferences, which another tab visit or another window changes.
    function namedPageUrl() {
        const url = new URL(window.location.href);
        const { activeTab, serverKey } = document.getElementById('librenms-sync-tabs')?.dataset ?? {};
        if (activeTab && url.searchParams.get('tab') !== activeTab) url.searchParams.set('tab', activeTab);
        if (serverKey && !url.searchParams.get('server_key')) url.searchParams.set('server_key', serverKey);
        return url.href;
    }

    // A filter request goes to the filter endpoint; its response names the page URL it shows.
    function pageUrl(read, xhr) {
        return read.url ?? xhr.getResponseHeader(PAGE_URL_HEADER);
    }

    // The number that a header of a draft answer names, or null when it names none (for example a login page).
    function numberOf(value) {
        const number = /^\d+$/.test(value ?? '') ? Number(value) : null;
        return Number.isSafeInteger(number) ? number : null;
    }

    // NetBox bundles htmx without a global, so its config is set through the meta that htmx reads on DOMContentLoaded.
    function disableHtmxHistory() {
        let meta = document.querySelector('meta[name="htmx-config"]');
        if (!meta) {
            meta = document.head.appendChild(document.createElement('meta'));
            meta.name = 'htmx-config';
            meta.content = '{}';
        }
        meta.content = JSON.stringify({ ...JSON.parse(meta.content), historyEnabled: false });
    }

    // htmx assigns window.onpopstate in its ready callback, just before the body's first htmx:load.
    function takeHistory(event) {
        if (event.target !== document.body) return;
        document.body.removeEventListener('htmx:load', takeHistory);
        if (!document.getElementById(LOADER_ID)) return;
        // Replace htmx's handler and keep no reference to it, so no history snapshot is ever installed.
        window.onpopstate = () => {
            leavePage();
            closeDialog(() => navigate(window.location.href, 'none'));
        };
        writeHistory(namedPageUrl(), 'replace');
    }

    /**
     * Close the open dialog, which belongs to the page that Back or Forward leaves, and then continue.
     *
     * @param {function(): void} next - Runs when no dialog shows: Bootstrap closes one with a transition.
     * @returns {void}
     */
    function closeDialog(next) {
        // NetBox renders its own modal with the same ID after this one, so the dialog is the first.
        const dialog = document.querySelector(DIALOG);
        if (!dialog?.classList.contains('show')) {
            next();
            return;
        }
        // Bootstrap ignores a close while the dialog still opens.
        dialog.addEventListener('shown.bs.modal', closeHtmxModal, { once: true });
        dialog.addEventListener('hidden.bs.modal', () => {
            dialog.removeEventListener('shown.bs.modal', closeHtmxModal);
            next();
        }, { once: true });
        closeHtmxModal();
    }

    function leavePage() {
        departures += 1;
        returnsFocus = false;
    }

    // Give the focus that a closed dialog or a swap dropped to the row that opened the dialog, else to the active tab.
    function returnFocus() {
        const focused = document.activeElement;
        // The browser takes the focus out of a closed dialog only at its next rendering.
        const dropped = !focused || focused === document.body || Boolean(focused.closest(`${DIALOG}:not(.show)`));
        if (!dropped) return;
        // Another tab can have a row with the same key.
        const row = showsDraftOf(openedDialog) ? rowByKey(openedDialog.row) : null;
        const control = row?.querySelector('button[name="sync_one"]:not(:disabled)')
            || row?.querySelector(`${ROW_CHECKBOX}:not(:disabled)`)
            || document.querySelector('#librenms-sync-tabs .nav-link.active');
        control?.focus();
    }

    // ============================================
    // THE DRAFT WRITER
    // ============================================

    // The page holds the pane of every tab, so only the draft table of the active tab takes input.
    function draftTable() {
        const activeTab = document.getElementById('librenms-sync-tabs')?.dataset.activeTab;
        return (activeTab && document.getElementById(activeTab)?.querySelector(DRAFT_TABLE)) || null;
    }

    function rowKeys(boxes) {
        return boxes.map((box) => box.closest('tr[data-row-key]')?.dataset.rowKey).filter(Boolean);
    }

    // The keys of the rows that the page shows, which each write states.
    function shownKeys() {
        const rows = draftTable()?.querySelectorAll('tbody tr[data-row-key]') || [];
        return Array.from(rows).map((row) => row.dataset.rowKey).filter(Boolean);
    }

    // What the page shows now; a bulk submit takes it at the press, and a dialog at the click that opens it.
    function disclosure() {
        const shown = shownKeys();
        return {
            shown,
            checked: rowKeys(selectableBoxes(draftTable()).filter((box) => box.checked)),
            hiddenRows: writer.hiddenRows,
            tokens: shownTokens(shown),
        };
    }

    // Whether the rows of the table can require other rows: then a write states the evidence that the page shows.
    function hasRequiredRows() {
        return writer.table?.dataset.draftRequires !== undefined;
    }

    // The evidence of the rows *keys* as the page shows it, by row key.
    function shownTokens(keys) {
        const wanted = new Set(keys);
        const rows = Array.from(draftTable()?.querySelectorAll('tbody tr[data-evidence]') || []);
        return Object.fromEntries(
            rows.filter((row) => wanted.has(row.dataset.rowKey)).map((row) => [row.dataset.rowKey, row.dataset.evidence])
        );
    }

    function requiredKeys(row) {
        return (row.dataset.requires || '').split(' ').filter(Boolean);
    }

    function hiddenNotice() {
        return writer.table?.closest('[data-sync-filter-tab]')?.querySelector('[data-hidden-selection]');
    }

    // The members dialog changes every selected row, so it needs one, on this page or on another.
    function updateMembersButton() {
        const button = writer.table?.closest('[data-sync-filter-tab]')?.querySelector('#bulk-vc-member-button');
        if (button) button.disabled = !writer.hidden && !selectableBoxes(writer.table).some((box) => box.checked);
    }

    // The server renders both forms of the notice above the table; the page shows the one of the current number.
    function showHidden(count) {
        writer.hidden = count;
        const notice = hiddenNotice();
        if (!notice) return;
        notice.classList.toggle('d-none', count === 0);
        notice.querySelector('[data-hidden-one]').classList.toggle('d-none', count !== 1);
        notice.querySelector('[data-hidden-many]').classList.toggle('d-none', count === 1);
        notice.querySelector('[data-hidden-count]').textContent = String(count);
    }

    function csrfToken() {
        return document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
    }

    /**
     * Take the draft of a new presentation of the draft table: its draft ID, revision and command URLs.
     *
     * Only a writer with no write pending takes it: an accepted READ was sent after every write admitted
     * before it, and no input came after it. A table the writer took before keeps the writer's own
     * revision, which later acknowledgements moved on. The writer never goes back to an older revision of
     * its draft: it keeps its own and reads the tab again. A tab without a draft table is a presentation too:
     * it shows no draft, so nothing on it can be old.
     *
     * @returns {void}
     */
    function adoptPresentation() {
        const table = draftTable();
        if ((table && table === writer.table) || writesPending()) return;
        writer.table = table;
        writer.stale = false;
        writer.outdated = false;
        writer.choices.clear();
        if (!table) {
            Object.assign(writer, { draftId: null, revision: null, hidden: 0, hiddenRows: '', urls: {} });
            return;
        }
        const revision = Number(table.dataset.draftRevision);
        // A table of an older revision of this draft shows rows that a later command changed: read the tab again.
        const older = table.dataset.draftId === writer.draftId && revision < writer.revision;
        writer.draftId = table.dataset.draftId;
        writer.revision = older ? writer.revision : revision;
        writer.hidden = Number(table.dataset.draftHidden);
        writer.hiddenRows = table.dataset.draftHiddenRows;
        writer.urls = {
            selection: table.dataset.selectionUrl,
            choice: table.dataset.choiceUrl,
            option: table.dataset.optionUrl,
            clear: table.dataset.clearUrl,
            management: table.dataset.managementUrl,
        };
        updateMembersButton();
        // Also while the navigation that brought the table waits for its end: that READ is the stale one.
        if (older) navigate(window.location.href, 'replace');
    }

    function rowByKey(key) {
        // Compare the keys instead of building a selector: no row key may reach a selector.
        return Array.from(draftTable()?.querySelectorAll('tr[data-row-key]') || []).find((row) => row.dataset.rowKey === key);
    }

    /**
     * Read one row of the draft table again, when its turn comes; a row on no shown page is not read.
     *
     * @param {string} key - The row key.
     * @returns {void}
     */
    function readRow(key) {
        if (writer.queue.some((op) => op.kind === 'row' && op.key === key)) return;
        admit({
            kind: 'row',
            key,
            run: (op) => {
                // After a conflict the page reads the whole table again.
                if (!writer.stale) rowByKey(key)?.dispatchEvent(new CustomEvent(ROW_READ_EVENT));
                done(op);
            },
        });
    }

    // A navigation that waits shows the draft with its own history entry, so it is the fresh READ.
    function readResults() {
        // A filter from before the last work of the tabs never goes, so it is no READ to wait for.
        if (pendingForm && !(pendingForm.isConnected && filterMayStart(pendingForm))) endNavigation(pendingNav);
        if (pendingNav !== null) {
            // The waiting READ is the fresh one; when it shows no answer (it fails or is cancelled), the READ is owed.
            oweRead();
            return;
        }
        navigate(window.location.href, 'replace');
    }

    function withoutHash(url) {
        return url.split('#')[0];
    }

    // Whether the page owes a READ: one failed or was dropped, or the tabs show another page than the browser URL.
    function owesRead() {
        return page.owed !== null || withoutHash(page.shown) !== withoutHash(window.location.href);
    }

    // Record a READ that failed: the latest failure decides what Try again reads (a failed link click: its URL).
    function oweFailedRead(url) {
        page.owed = { url };
        renderNotice();
    }

    // Record a READ that did not go (a failed write dropped it) and keep an earlier failure's READ.
    function oweRead() {
        if (page.owed === null) page.owed = { url: null };
        renderNotice();
    }

    /**
     * Try again: the failed write goes first, then the owed READ, unless another READ already waits.
     *
     * The owed READ stays owed until an accepted READ settles it, so a READ that fails or is dropped again
     * keeps it.
     *
     * @returns {void}
     */
    function resume() {
        writer.failed = false;
        if (owesRead() && pendingNav === null) {
            const url = page.owed?.url ?? null;
            navigate(url ?? window.location.href, url ? 'push' : 'replace');
        }
        renderNotice();
        pump();
    }

    function schedule() {
        if (writer.timer === null) {
            writer.timer = setTimeout(() => {
                writer.timer = null;
                pump();
            }, BATCH_DELAY_MS);
        }
    }

    /**
     * Run a write: post it with the draft and the revision of the last acknowledgement, and end at its answer.
     *
     * The answer decides once: a success with a revision acknowledges the write; a conflict means that the
     * page is out of date; any other 4xx is the server's final refusal of this write (never sent again); a
     * network error, a 5xx or a success without a revision is a failure that the page tries again.
     *
     * @param {Object} op - The batch or the write.
     * @returns {void}
     */
    function sendWrite(op) {
        const fields = op.kind === 'batch' ? { assignments: JSON.stringify(Object.fromEntries(op.rows)) } : op.fields;
        const body = new FormData();
        body.set('draft_id', writer.draftId);
        body.set('expected_revision', String(writer.revision));
        body.set('shown', JSON.stringify(shownKeys()));
        if (hasRequiredRows()) {
            body.set('tokens', JSON.stringify(op.kind === 'batch' ? op.tokens : shownTokens(shownKeys())));
        }
        Object.entries(fields).forEach(([name, value]) => body.set(name, value));
        fetch(op.kind === 'batch' ? writer.urls.selection : op.url, {
            method: 'POST',
            body,
            credentials: 'same-origin',
            headers: { 'X-CSRFToken': csrfToken() },
        })
            .then((response) => {
                const revision = response.ok ? numberOf(response.headers.get(REVISION_HEADER)) : null;
                const hidden = response.ok ? numberOf(response.headers.get(HIDDEN_HEADER)) : null;
                if (revision !== null && hidden !== null) {
                    return acknowledge(response, revision, hidden);
                }
                if (response.ok) {
                    // A success without these numbers is no answer of the draft, for example a login page.
                    failure(op);
                } else if (response.status < 500) {
                    return response.text().then((text) => {
                        if (isConflict(response.status, text)) {
                            dropDraft(CONFLICT);
                        } else {
                            refusal(op, answerErrorMessage(text, response.headers.get('Content-Type'), response.status));
                        }
                    }, () => failure(op));
                } else {
                    failure(op);
                }
                return null;
            }, () => failure(op))
            .finally(() => done(op));
    }

    // Take the answer of a write; on a table with required rows its body says which shown rows are selected.
    function acknowledge(response, revision, hidden) {
        writer.revision = revision;
        writer.hiddenRows = response.headers.get(HIDDEN_ROWS_HEADER);
        showHidden(hidden);
        updateMembersButton();
        if (hasRequiredRows()) return response.json().then(showSelection, readResults);
        let events = {};
        try {
            events = JSON.parse(response.headers.get('HX-Trigger') || '{}');
        } catch (_) {
            events = {};
        }
        if (events[ROW_STALE_EVENT]) readRow(events[ROW_STALE_EVENT].key);
        if (Object.hasOwn(events, RESULTS_STALE_EVENT)) readResults();
        return null;
    }

    /**
     * Show the selection that a write left, and read the rows that the page shows otherwise than the server.
     *
     * @param {{checked: string[], refused: string[], read: string[], hidden_refused: string[]}} state - The shown
     *     rows that a submit writes, the selected ones that it refuses, the ones whose cells changed, and the names
     *     of the refused rows that the page does not show.
     * @returns {void}
     */
    function showSelection(state) {
        const read = new Set(state.read);
        // Later input is newer than this answer, and its own answer comes after it.
        if (!writer.queue.some((op) => WRITES.has(op.kind))) {
            const [checked, refused] = [new Set(state.checked), new Set(state.refused)];
            draftTable()?.querySelectorAll('tbody tr[data-row-key]').forEach((row) => {
                const key = row.dataset.rowKey;
                const box = row.querySelector(ROW_CHECKBOX);
                if (box && !box.disabled) box.checked = checked.has(key);
                if ((row.dataset.evidenceChanged !== undefined) !== refused.has(key)) read.add(key);
            });
            updateMembersButton();
            const names = hiddenNotice()?.querySelector('[data-hidden-refused]');
            names?.classList.toggle('d-none', !state.hidden_refused.length);
            names?.querySelector('[data-hidden-refused-names]').replaceChildren(state.hidden_refused.join(', '));
        }
        if (read.size === 1) {
            readRow(read.values().next().value);
        } else if (read.size) {
            readResults();
        }
    }

    // The draft commands answer a conflict with 409 and no body; every other 409 gives its reason.
    function isConflict(status, body) {
        return status === 409 && !body;
    }

    // An action that acts on what the page shows: a dialog, and each command but a refresh.
    function isAction(op) {
        return op.kind === 'dialog' || (op.kind === 'command' && op.command !== 'refresh');
    }

    /**
     * The draft can differ from the page: drop the unsent input and the waiting actions, and read the draft again.
     *
     * The operations that wait run after the write in flight ends, so a navigation that waits is the READ.
     *
     * @param {?string} reason - What the page says, or null when it says it elsewhere.
     * @returns {void}
     */
    function dropDraft(reason) {
        const lost = writer.queue.some((op) => WRITES.has(op.kind)) ? INPUT_LOST : null;
        writer.stale = true;
        dropQueued((op) => WRITES.has(op.kind) || isAction(op), null);
        clearTimeout(writer.timer);
        writer.timer = null;
        if (reason || lost) showMessage([reason, lost].filter(Boolean).join(' '));
        readResults();
    }

    /**
     * The server refused one write for good (a VRF that is gone, a row it no longer offers, no permission):
     * drop it, keep every other operation, say so, and read the tab so that it shows what the server has.
     *
     * @param {Object} op - The refused batch or write.
     * @param {string} reason - The reason that the server gave.
     * @returns {void}
     */
    function refusal(op, reason) {
        // The row shows the choice of the server again when the tab is read; a later choice stays.
        if (op.row && writer.choices.get(op.row) === op.fields.value) writer.choices.delete(op.row);
        writer.outdated = true;
        // A queued action would act on what the page shows; the user acts again on the fresh presentation.
        dropQueued(isAction, null);
        showMessage(`The server refused this change. ${reason}`);
        readResults();
    }

    function failure(op) {
        // The write goes first again at the retry; a newer state of a row that the user set meanwhile goes after it.
        writer.queue.unshift(op);
        writer.failed = true;
        // A READ that waits is dropped with the other operations, and the page owes it.
        const dropsRead = writer.queue.some((other) => SUPERSEDED_READS.has(other.kind));
        dropQueued((other) => !WRITES.has(other.kind), new Error('The selection is not saved.'));
        if (dropsRead) oweRead();
        renderNotice();
    }

    function showMessage(text) {
        message = text;
        clearTimeout(messageTimer);
        messageTimer = setTimeout(() => {
            message = null;
            renderNotice();
        }, CONFLICT_NOTICE_MS);
        renderNotice();
    }

    /**
     * Render the notice from the writer and the page record: a failed write or an owed READ offers Try
     * again, and a transient message shows until it goes away. A READ that waits is the owed READ itself.
     *
     * @returns {void}
     */
    function renderNotice() {
        const retries = writer.failed || (owesRead() && pendingNav === null);
        const state = writer.failed
            ? 'The selection is not saved, so the tab cannot change until it is.'
            : retries
              ? 'The tab could not be loaded.'
              : null;
        const text = [message, state].filter(Boolean).join(' ');
        let notice = document.getElementById(NOTICE_ID);
        if (!text) {
            notice?.remove();
            return;
        }
        if (!notice) {
            notice = document.createElement('div');
            notice.id = NOTICE_ID;
            notice.className = 'alert alert-warning shadow-sm position-fixed top-0 start-50 translate-middle-x mt-2';
            notice.style.zIndex = '1090';
            notice.setAttribute('role', 'alert');
            document.body.appendChild(notice);
        }
        notice.replaceChildren(document.createTextNode(text));
        notice.dataset.draftNotice = retries ? 'failed' : 'conflict';
        if (retries) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn btn-sm btn-warning ms-2';
            button.textContent = 'Try again';
            button.addEventListener('click', resume);
            notice.appendChild(button);
        }
    }

    // Input joins the batch at the tail; behind any other operation it starts a new batch, which goes after it.
    function tailBatch() {
        const tail = writer.queue.at(-1);
        if (tail?.kind === 'batch') return tail;
        const batch = { kind: 'batch', rows: new Map(), tokens: {}, run: sendWrite };
        writer.queue.push(batch);
        return batch;
    }

    function setRowState(checkbox) {
        const row = checkbox.closest('tr[data-row-key]');
        if (!row) return;
        const checked = checkbox.checked;
        const batch = tailBatch();
        // A row that waits for its member shows no evidence: the user picks it and approves nothing.
        const token = checked ? row.dataset.evidence ?? null : null;
        batch.rows.set(row.dataset.rowKey, { state: checked ? 'on' : 'none', token });
        if (checked) Object.assign(batch.tokens, shownTokens(requiredKeys(row)));
    }

    // Tick the shown rows that the checked rows require, as the server selects them; its answer corrects this.
    function tickRequiredRows(boxes) {
        if (!document.getElementById('autoSelectLagMembers')?.checked) return;
        const required = new Set(boxes.filter((box) => box.checked).flatMap((box) => requiredKeys(box.closest('tr'))));
        if (!required.size) return;
        selectableBoxes(draftTable()).forEach((box) => {
            if (required.has(box.closest('tr').dataset.rowKey)) box.checked = true;
        });
    }

    /**
     * Return the evidence token of each management row as the page shows it, by row key.
     *
     * The table carries the tokens of every management row, also of one that no page shows; a row that
     * the page shows gives its own token, which a row READ can have changed.
     *
     * @param {HTMLTableElement} table - The writer's draft table.
     * @returns {Object<string, string>} The tokens.
     */
    function shownManagementEvidence(table) {
        const evidence = JSON.parse(table.dataset.managementEvidence);
        table.querySelectorAll('tr[data-row-key][data-mgmt-ip="true"]').forEach((row) => {
            if (row.dataset.evidence) {
                evidence[row.dataset.rowKey] = row.dataset.evidence;
            } else {
                delete evidence[row.dataset.rowKey];
            }
        });
        return evidence;
    }

    function selectableBoxes(table) {
        return Array.from(table?.querySelectorAll(ROW_CHECKBOX) || []).filter((box) => !box.disabled);
    }

    /**
     * Return whether the writer can take input on *table*; else the page says so and reads the tab again.
     *
     * Input has no draft to go to on a table whose draft the writer did not take, or while the page waits
     * for a fresh presentation. The page never drops such input without a notice.
     *
     * @param {?HTMLTableElement} table - The draft table of the input.
     * @returns {boolean} True when the input can go to the writer's draft.
     */
    function accepts(table) {
        if (!writer.stale && table && table === writer.table) return true;
        showMessage(INPUT_LOST);
        readResults();
        return false;
    }

    /**
     * Take one user input on the writer's draft table.
     *
     * @param {HTMLInputElement[]} boxes - The row checkboxes the input set.
     * @returns {void}
     */
    function takeInput(boxes) {
        bumpInputEpoch();
        boxes.forEach(setRowState);
        if (hasRequiredRows()) tickRequiredRows(boxes);
        updateMembersButton();
        schedule();
        pump();
    }

    function enqueue(write) {
        bumpInputEpoch();
        // A choice of the same row that is the last queued operation is replaced: the last choice counts.
        const tail = writer.queue.at(-1);
        if (write.row && tail?.kind === 'write' && tail.row === write.row) {
            tail.fields = write.fields;
            return;
        }
        admit({ kind: 'write', ...write, run: sendWrite });
    }

    document.addEventListener('change', function (event) {
        const control = event.target;
        if (!(control instanceof Element)) return;
        const table = control.closest(DRAFT_TABLE);
        if (table && control.matches('th input.toggle')) {
            if (!accepts(table)) return;
            const boxes = selectableBoxes(table).filter((box) => box.checked !== control.checked);
            boxes.forEach((box) => {
                box.checked = control.checked;
            });
            takeInput(boxes);
        } else if (table && control.matches(ROW_CHECKBOX)) {
            if (accepts(table)) takeInput([control]);
        } else if (table && control.matches('select[data-draft-choice]')) {
            const row = control.closest('tr[data-row-key]');
            const key = row?.dataset.rowKey;
            if (!key) return;
            const shown = writer.choices.get(key)
                ?? (Array.from(control.options).find((option) => option.defaultSelected) || control.options[0])?.value;
            // TomSelect can announce the value the row shows already; only a new value is a choice.
            if (control.value === shown) return;
            if (!control.value && ['group', 'member'].includes(control.dataset.draftChoice)) {
                // The Backspace key of TomSelect empties the select; an empty value is no choice here.
                if (control.tomselect) control.tomselect.setValue(shown, true);
                else control.value = shown;
                return;
            }
            if (!accepts(table)) return;
            writer.choices.set(key, control.value);
            enqueue({ url: writer.urls.choice, row: key, fields: { row: key, value: control.value } });
        } else if (control.matches('#autoSelectLagMembers') && draftTable()) {
            if (!accepts(draftTable())) return;
            enqueue({ url: writer.urls.option, fields: { auto_select: control.checked ? 'on' : 'off' } });
        } else if (control.matches('#set-primary-ip-toggle-cb') && draftTable()) {
            if (!accepts(draftTable())) return;
            const evidence = JSON.stringify(shownManagementEvidence(draftTable()));
            enqueue({ url: writer.urls.management, fields: { selected: control.checked ? 'on' : 'off', evidence } });
        }
    });

    // A shift-click sets every row from the last clicked row to this one to the state of the last clicked row.
    // The last clicked row is a row key of the draft, so it stays also when a READ replaces the table.
    document.addEventListener('click', function (event) {
        const box = event.target;
        if (!(box instanceof HTMLInputElement) || !box.matches(ROW_CHECKBOX)) return;
        const table = box.closest(DRAFT_TABLE);
        if (!table) return;
        const last = writer.anchor;
        writer.anchor = { draftId: table.dataset.draftId, key: box.closest('tr[data-row-key]')?.dataset.rowKey };
        if (!event.shiftKey || last?.draftId !== table.dataset.draftId) return;
        const anchor = rowByKey(last.key)?.querySelector(ROW_CHECKBOX);
        if (!anchor || anchor === box) return;
        const boxes = selectableBoxes(table);
        const [start, end] = [boxes.indexOf(anchor), boxes.indexOf(box)].sort((a, b) => a - b);
        if (start === -1) return;
        const range = boxes.slice(start, end + 1);
        range.forEach((other) => {
            other.checked = anchor.checked;
        });
        if (accepts(table)) takeInput(range);
    });

    // Clear clears every selected row that the page does not show; the answer gives the new number.
    document.addEventListener('click', function (event) {
        const clear = event.target instanceof Element ? event.target.closest('[data-clear-hidden]') : null;
        if (clear && accepts(draftTable())) enqueue({ url: writer.urls.clear, fields: {} });
    });

    // The unload carries the row states that no batch carries yet; the server takes them only for the last
    // acknowledged revision. A write or command that waits is lost with the page (the unload prompt asks), so the
    // rows go without it. While one runs, nobody knows the revision that it leaves, so nothing goes.
    window.addEventListener('pagehide', function () {
        if (writer.stale || !writer.urls.selection || (writer.running && writes(writer.running))) return;
        const rows = new Map();
        const tokens = {};
        writer.queue.filter((op) => op.kind === 'batch').forEach((op) => {
            op.rows.forEach((state, key) => rows.set(key, state));
            Object.assign(tokens, op.tokens);
        });
        if (!rows.size) return;
        const body = new FormData();
        body.set('csrfmiddlewaretoken', csrfToken());
        body.set('draft_id', writer.draftId);
        body.set('expected_revision', String(writer.revision));
        body.set('shown', JSON.stringify(shownKeys()));
        if (hasRequiredRows()) body.set('tokens', JSON.stringify(tokens));
        body.set('assignments', JSON.stringify(Object.fromEntries(rows)));
        navigator.sendBeacon(writer.urls.selection, body);
        writer.queue = writer.queue.filter((op) => op.kind !== 'batch');
    });

    // A write that no answer acknowledged yet could be lost with the page, so the browser asks first.
    window.addEventListener('beforeunload', function (event) {
        if (!writesPending()) return;
        event.preventDefault();
        event.returnValue = '';
    });

    function isBulkSubmit(event) {
        return !['sync_one', 'create_vrf', 'rebind_one'].includes(event.detail.triggeringEvent?.submitter?.name);
    }

    // Say that an action did not go, because the page replaced the control that the user pressed.
    function reportNotSent() {
        showMessage('The tab changed; the action was not sent. Check the row and try again.');
    }

    /**
     * Return whether an action of one row can go: the page shows the row with the choices that the draft holds.
     *
     * After a choice the row shows its old values until the page reads it again. The page also shows old values after
     * a dialog changed the draft, after a refused write, and after another window changed the draft.
     *
     * @param {?string} key - The row key.
     * @returns {boolean} False when the action must not go; the page then says so.
     */
    function takesRowAction(key) {
        if (!writer.choices.has(key) && !writer.outdated && !writer.stale) return true;
        reportNotSent();
        return false;
    }

    /**
     * Lock the dialog of a command: from the press until the answer it takes no input, so it shows what goes.
     *
     * A control can wait for the answer of its own request, a check of its value: the command overtakes it.
     *
     * @param {HTMLElement} elt - The form of the dialog.
     * @returns {function(): void} Unlocks the dialog; a dialog that closed meanwhile stays locked.
     */
    function lockDialog(elt) {
        const dialog = elt.closest(DIALOG);
        const controls = Array.from(dialog.querySelectorAll(DIALOG_CONTROLS));
        controls.forEach((control) => {
            control.dispatchEvent(new CustomEvent('htmx:abort', { bubbles: true, detail: { elt: control } }));
            control.disabled = true;
        });
        // A disabled button loses the focus, and Escape works only while the focus is in the dialog.
        dialog.focus();
        return () => {
            if (!dialog.classList.contains('show')) return;
            controls.forEach((control) => {
                control.disabled = false;
            });
        };
    }

    /**
     * Admit one command of a marked element; it sends its request when its turn comes.
     *
     * The command keeps the path, the submit button and the form values of its start, the evidence of the row
     * that a row action syncs and the rows that a bulk submit showed: the user approved what the page showed
     * then, and htmx would post the form and the last clicked button as they are when the command runs.
     *
     * @param {CustomEvent} event - The element's htmx:confirm event.
     * @param {string} command - The element's data-draft-command value.
     * @param {function(boolean): void} issue - The htmx function that sends the request.
     * @returns {void}
     */
    function admitCommand(event, command, issue) {
        const elt = event.detail.elt;
        const values = elt instanceof HTMLFormElement ? new FormData(elt) : null;
        const unlock = DIALOG_COMMANDS.has(command) ? lockDialog(elt) : null;
        // No request goes, so the page treats it as a request without an answer: the submit button works again.
        const refuse = () => {
            unlock?.();
            elt.dispatchEvent(new CustomEvent('librenmsRequestFailed', { bubbles: true, detail: { elt } }));
        };
        const submitter = event.detail.triggeringEvent?.submitter;
        const notSent = () => {
            refuse();
            reportNotSent();
        };
        const claims = command === 'draft' && isBulkSubmit(event);
        const row = submitter?.closest('tr[data-row-key]')?.dataset.rowKey ?? null;
        // After a choice the row shows its old values until the page reads it again.
        if (row !== null && writer.choices.has(row)) {
            notSent();
            return;
        }
        admit({
            kind: 'command',
            command,
            elt,
            unlock,
            claims,
            // The user chose in a dialog for the selection that the page showed at the click that opened it.
            disclosure: claims ? disclosure() : command === 'choice' ? openedDialog.disclosure : null,
            // Each command names the draft that it was started on: a dialog that of its opening, any other that of its press.
            version: DIALOG_COMMANDS.has(command) ? openedDialog.version : shownVersion(),
            path: event.detail.path,
            submitter: submitter?.name ? { name: submitter.name, value: submitter.value } : null,
            values,
            // A row action syncs the row that the page shows: its evidence names the row's state and VRF.
            row,
            departures,
            evidence: submitter?.name === 'sync_one' ? rowByKey(submitter.value)?.dataset.evidence || '' : null,
            xhr: null,
            run: (op) => {
                // An operation before it replaced its element (a refresh), or the page shows an old state and
                // the fresh presentation has not come: it never goes with what the page shows now.
                if (!elt.isConnected || (isAction(op) && (writer.outdated || writer.stale))) {
                    notSent();
                    done(op);
                    return;
                }
                if (op.claims && writer.hidden && writer.hiddenRows !== op.disclosure.hiddenRows) {
                    // The input before the submit changed which selected rows the page does not show.
                    refuse();
                    showMessage('The selected rows that this page does not show changed. Check them and submit again.');
                    done(op);
                    return;
                }
                issue(true);
                // htmx sends a command at once, or drops it (hx-sync, validation) with no event: then it ends here.
                if (!op.xhr) finishCommand(op, null, false);
            },
            drop: (error) => (error ? refuse() : notSent()),
        });
    }

    // A command (data-draft-command), a dialog of the draft and a filter request take their turn in the queue.
    document.addEventListener('htmx:confirm', function (event) {
        const elt = event.detail.elt;
        if (elt.matches?.(DIALOG_OPENER)) {
            event.preventDefault();
            const notOpened = () => showMessage('The tab changed, so the dialog did not open. Open it again.');
            if (writer.stale) {
                notOpened();
                return;
            }
            admit({
                kind: 'dialog',
                departures,
                row: elt.closest('tr[data-row-key]')?.dataset.rowKey ?? null,
                disclosure: disclosure(),
                run: (op) => {
                    // The writes before the dialog have ended, so this is the revision that they left.
                    op.version = shownVersion();
                    if (op.departures === departures) {
                        if (elt.isConnected) event.detail.issueRequest(true);
                        else notOpened();
                    }
                    done(op);
                },
                drop: (error) => {
                    if (!error) notOpened();
                },
            });
            return;
        }
        const command = elt.matches?.(COMMAND) ? elt.dataset.draftCommand : null;
        if (command) {
            const issue = event.detail.issueRequest;
            if (event.detail.question) {
                // The page's confirmation dialog asks first and then calls detail.issueRequest: the command
                // is admitted only after the user confirmed.
                event.detail.issueRequest = () => admitCommand(event, command, issue);
            } else {
                event.preventDefault();
                admitCommand(event, command, issue);
            }
            return;
        }
        if (!elt.matches?.('.sync-filter-form')) return;
        let epoch = filterEpochs.get(event.detail.triggeringEvent);
        if (!filterMayStart(elt)) {
            // The refused filter replaces no READ and leaves the queue free.
            event.preventDefault();
            endFilter(elt, event.detail.target);
            endNavigation(epoch);
            return;
        }
        if (epoch === undefined) {
            // The identity is taken before htmx queues the request behind a running READ.
            epoch = reserveNavigation(elt);
            filterEpochs.set(event.detail.triggeringEvent, epoch);
        } else if (epoch !== navEpoch) {
            // htmx sends a delayed or queued filter that a newer navigation replaced.
            event.preventDefault();
            return;
        }
        if (idle() && !writer.failed) return;
        event.preventDefault();
        admit({
            kind: 'filter',
            run: (op) => {
                event.detail.issueRequest(true);
                done(op);
            },
            drop: (error) => {
                if (error) endNavigation(epoch);
            },
        });
    });

    // A search takes its identity when the user types or commits an IME composition, before the search delay: a
    // navigation sent before then cannot replace the search field, and a later one replaces the search.
    function reserveSearch(event) {
        const field = event.target;
        if (!(field instanceof HTMLInputElement) || !field.matches('.sync-filter-search')) return;
        if (!field.form?.matches('.sync-filter-form') || !filterMayStart(field.form)) return;
        filterEpochs.set(event, reserveNavigation(field.form));
    }
    // The search triggers of _sync_filter_form.html that wait for the search delay.
    ['input', 'compositionend'].forEach((type) => document.addEventListener(type, reserveSearch));

    /**
     * End the command *op* when its answer comes: before htmx swaps the answer (so the writer can take a
     * table that the answer brings), or at the end of a request that swaps nothing.
     *
     * A command that changed the draft answers with the revision it left, and the input made during the
     * command goes with it. Each answer asks for the tab's results again.
     *
     * @param {Object} op - The running command.
     * @param {?XMLHttpRequest} xhr - The command's request; null when htmx sent none.
     * @param {boolean} succeeded - Whether the answer is a success.
     * @returns {void}
     */
    function finishCommand(op, xhr, succeeded) {
        if (writer.running !== op) return;
        const revision = succeeded ? numberOf(xhr.getResponseHeader(REVISION_HEADER)) : null;
        // An answer about another draft says nothing about the one that the page shows now.
        const shown = showsDraftOf(op);
        if (revision !== null && shown) {
            writer.revision = revision;
            // A dialog changed rows that the page still shows as they were; its answer asks for the results.
            if (op.command === 'choice') writer.outdated = true;
        } else if (revision === null && op.command === 'choice' && op.xhr) {
            refuseDialog(op, xhr);
        } else if (op.claims && op.xhr && shown) {
            // A claim that htmx did not send left the draft as it was.
            // No claim, or its answer is lost: the input made during the submit cannot go, and the page reads the draft.
            dropDraft(null);
        }
        op.unlock?.();
        done(op);
    }

    /**
     * Show why a dialog did not store its choices: in the dialog, or on the page when the user closed or left it.
     *
     * Only a refusal says that nothing was stored. After a conflict, a lost answer or a server error the draft
     * can differ from the page, so the page reads it and the dialog stores nothing more.
     *
     * @param {Object} op - The command of the dialog.
     * @param {XMLHttpRequest} xhr - Its answer, or a request without one.
     * @returns {void}
     */
    function refuseDialog(op, xhr) {
        const open = op.departures === departures && op.elt.closest(DIALOG)?.classList.contains('show');
        const conflicts = isConflict(xhr.status, xhr.responseText);
        const refused = !conflicts && xhr.status >= 400 && xhr.status < 500;
        const reason = conflicts
            ? `Not stored. ${CONFLICT}`
            : refused
              ? `Not stored. ${xhrErrorMessage(xhr)}`
              : `The save was not confirmed. ${xhr.status ? xhrErrorMessage(xhr) : 'The server did not answer.'}`;
        // A notice of the page would cover the open dialog, so the dialog says it.
        if (open) showDialogRefusal(op.elt, refused ? reason : `${reason} Close this dialog and open it again.`);
        // The dialog shows the choices from before the change, so it must not store them.
        if (!refused) op.unlock = null;
        if (!refused && showsDraftOf(op)) {
            dropDraft(open ? null : reason);
        } else if (!open) {
            showMessage(reason);
        }
    }

    function isCommandAnswer(detail) {
        return writer.running?.kind === 'command' && writer.running.xhr === detail.xhr;
    }

    // Whether the request is a command that the user started on a page that they left since.
    function isLeftCommand(detail) {
        return isCommandAnswer(detail) && writer.running.departures !== departures;
    }

    // Whether the request opens a dialog on a page that the user left since.
    function isLeftDialog(xhr) {
        return dialogs.has(xhr) && dialogs.get(xhr).departures !== departures;
    }

    /**
     * Show the error of a command or a dialog as a page message when the user left its page.
     *
     * @param {XMLHttpRequest} xhr - The failed request.
     * @param {string} text - The error.
     * @returns {boolean} Whether the user left the page; else the caller shows the error.
     */
    function reportLeftError(xhr, text) {
        const left = isLeftCommand({ xhr }) || isLeftDialog(xhr);
        if (left) showMessage(text);
        return left;
    }

    document.addEventListener('htmx:afterRequest', function (event) {
        // A page READ whose swap did not happen leaves no flag behind for a later request.
        pageSwap = false;
        const read = reads.get(event.detail.xhr);
        if (read && !read.rowKey && !read.region) endNavigation(read.navEpoch);
    });

    document.addEventListener(RESULTS_STALE_EVENT, function (event) {
        const op = writer.running;
        // The choices of a dialog change no other tab, and a read would discard what the user changed there.
        if (op?.command === 'choice' && event.target === op.elt && !showsDraftOf(op)) return;
        readResults();
    });

    // ============================================
    // NAVIGATION AND THE READ GATE
    // ============================================

    disableHtmxHistory();
    document.body.addEventListener('htmx:load', takeHistory);
    document.addEventListener('DOMContentLoaded', adoptPresentation);

    document.addEventListener('click', function (event) {
        if (event.defaultPrevented || event.button !== 0) return;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const link = event.target instanceof Element ? event.target.closest(NAVIGATION_LINKS) : null;
        if (!link) return;
        event.preventDefault();
        leavePage();
        navigate(link.href, 'push');
    });

    document.addEventListener('htmx:configRequest', function (event) {
        const elt = event.detail.elt;
        const parameters = event.detail.parameters;
        const op = writer.running;
        if (elt.id === LOADER_ID) {
            event.detail.path = event.detail.triggeringEvent.detail.url;
            return;
        }
        if (op?.kind === 'command' && op.elt === elt && op.values) {
            // The request posts the form and the button as they were when the user started the command.
            event.detail.path = op.path;
            Array.from(elt.elements).forEach((control) => control.name && parameters.delete(control.name));
            new Set(op.values.keys()).forEach((name) => parameters.delete(name));
            op.values.forEach((value, name) => parameters.append(name, value));
            if (op.submitter) parameters.set(op.submitter.name, op.submitter.value);
            if (op.evidence !== null) parameters.set('evidence', op.evidence);
            if (op.disclosure) {
                parameters.set('shown', JSON.stringify(op.disclosure.shown));
                parameters.set('checked', JSON.stringify(op.disclosure.checked));
                parameters.set('hidden_rows', op.disclosure.hiddenRows);
            }
        }
        if (['draft', 'confirm', 'choice'].includes(elt.dataset?.draftCommand)) {
            // The choices of a dialog replace the ones that it showed, so they go only to that revision.
            const { draftId, revision } = op.command === 'choice' || !showsDraftOf(op) ? op.version : writer;
            if (draftId) {
                parameters.set('draft_id', draftId);
                parameters.set('expected_revision', String(revision));
            }
        }
        if (elt.dataset?.draftCommand === 'choice') {
            parameters.set('tokens', JSON.stringify(op.disclosure.tokens));
        }
    });

    document.addEventListener('htmx:beforeRequest', function (event) {
        const { elt, xhr } = event.detail;
        const op = writer.running;
        // htmx fires this one on the element that sends the request, before any swap.
        if (op?.kind === 'command' && !op.xhr && elt === op.elt) {
            op.xhr = xhr;
            // Not an htmx event: htmx fires those on the element, which another script can remove meanwhile.
            xhr.addEventListener('loadend', () => finishCommand(op, xhr, xhr.status >= 200 && xhr.status < 300));
        }
        if (elt.matches(DIALOG_OPENER)) dialogs.set(xhr, op);
        if (elt.id === LOADER_ID) {
            const { url, history, navEpoch: epoch } = event.detail.requestConfig.triggeringEvent.detail;
            reads.set(xhr, { navEpoch: epoch, inputEpoch, url, history });
        } else if (elt.matches('.sync-filter-form')) {
            // The filter keeps the identity it took at its first confirm.
            const epoch = filterEpochs.get(event.detail.requestConfig.triggeringEvent);
            reads.set(xhr, { navEpoch: epoch, inputEpoch, url: null, history: 'push', form: elt });
        } else if (elt.matches('tr[data-row-key]') && elt.closest(DRAFT_TABLE)) {
            reads.set(xhr, { navEpoch, inputEpoch, rowKey: elt.dataset.rowKey });
        } else if (draftTable() && event.detail.target?.contains(draftTable())) {
            // A tab fragment or a data refresh replaces the draft table too. A fragment is sent outside the
            // queue; a refresh is a command, which runs when nothing else does.
            const command = isCommandAnswer(event.detail);
            reads.set(xhr, { navEpoch, inputEpoch, shown: page.shown, region: true, draft: true, sentIdle: command || !writesPending() });
        } else if (event.detail.requestConfig.verb === 'get' && event.detail.target?.closest?.('#librenms-sync-tabs')) {
            // Any other READ of a tab region, such as a tab fragment that the cache check reloads.
            reads.set(xhr, { navEpoch, inputEpoch, shown: page.shown, region: true, draft: false });
        }
    });

    // The gate runs before htmx reads any header, out-of-band content or swap of the response.
    document.addEventListener('htmx:beforeOnLoad', function (event) {
        const read = reads.get(event.detail.xhr);
        if (!read || read.region) return;
        const superseded = read.navEpoch !== navEpoch;
        if (superseded && !inFilterRun(read)) {
            event.preventDefault();
        } else if (read.inputEpoch !== inputEpoch) {
            event.preventDefault();
            // A later filter of the same form reads the page after this one.
            if (superseded) return;
            if (read.rowKey) {
                readRow(read.rowKey);
            } else {
                const url = pageUrl(read, event.detail.xhr);
                // A filter answer without its page URL (an error) reads the page of the browser URL.
                navigate(url ?? window.location.href, url ? read.history : 'replace');
            }
        } else {
            read.accepted = true;
        }
    });

    // htmx writes its history before the swap too, so the swapped content reads the new URL.
    document.addEventListener('htmx:beforeSwap', function (event) {
        const read = reads.get(event.detail.xhr);
        const sender = event.detail.requestConfig.elt;
        if (isLeftDialog(event.detail.xhr)) {
            event.detail.shouldSwap = false;
            return;
        }
        if (event.detail.target.closest(DIALOG) && !htmxSwapsNothing(event.detail.xhr)) {
            if (isLeftCommand(event.detail)) {
                if (event.detail.shouldSwap) {
                    // The dialog stays as it is; the out-of-band messages of the answer still show.
                    event.detail.target = document.createElement('div');
                    showMessage('An action needs your confirmation, but you left its page. Go back and start it again.');
                }
            } else if (!sender.closest(DIALOG)) {
                // Only a dialog of the draft stores choices, so only its opener keeps a disclosure.
                openedDialog = dialogs.get(event.detail.xhr) ?? {
                    row: isCommandAnswer(event.detail)
                        ? writer.running.row
                        : sender.closest('tr[data-row-key]')?.dataset.rowKey ?? null,
                    disclosure: null,
                    // The answer names the revision that its command left.
                    version: { ...shownVersion(), revision: numberOf(event.detail.xhr.getResponseHeader(REVISION_HEADER)) ?? writer.revision },
                };
            }
        }
        if (read?.region) {
            // Decided here, not in beforeOnLoad: the fragment loader reads the request outcome, and only a swap is held.
            // A navigation or a search that started after the READ was sent replaces it; a draft region also
            // waits for the writes. The page then reads the page of the browser URL (a navigation that waits is that READ).
            const draftChanged = read.draft && (read.inputEpoch !== inputEpoch || !read.sentIdle);
            // A filter that ran when the READ was sent has the same epoch, and its answer shows another page.
            if (read.navEpoch !== navEpoch || read.shown !== page.shown || draftChanged) {
                event.detail.shouldSwap = false;
                readResults();
            }
        }
        if (isCommandAnswer(event.detail) && event.detail.shouldSwap) {
            finishCommand(writer.running, event.detail.xhr, !event.detail.isError);
        }
        if (read?.region) return;
        if (read?.accepted && read.rowKey && event.detail.shouldSwap && !isRowOf(event.detail.serverResponse, read.rowKey)) {
            // The answer is not the row (for example a login page), so the page reads the tab instead.
            event.detail.shouldSwap = false;
            readResults();
            return;
        }
        if (!read?.accepted || read.rowKey || event.defaultPrevented || !event.detail.shouldSwap) return;
        const url = pageUrl(read, event.detail.xhr);
        if (!url || (read.url && !isPageOfThisServer(event.detail.serverResponse))) {
            // The answer is no page of these sync tabs (a blocked server selection, a page of another server, or a
            // filter answer without its page URL such as a login page), so the page loads whole.
            event.detail.shouldSwap = false;
            window.location.assign(url ?? window.location.href);
            return;
        }
        writeHistory(url, read.history);
        pageSwap = Boolean(read.url);
    });

    // A page READ shows only the sync tabs and the merge banner: the page's own out-of-band parts (NetBox's empty
    // messages container) would remove the messages that the last request showed.
    document.addEventListener('htmx:oobBeforeSwap', function (event) {
        if (pageSwap && event.detail.target.id !== MERGE_BANNER_ID) event.detail.shouldSwap = false;
    });

    // htmx parses an answer as if no script ran, so the controls in a <noscript> become real ones. This runs before
    // every other listener of the swap.
    document.addEventListener('htmx:afterSwap', function () {
        document.querySelectorAll('#librenms-sync-tabs noscript').forEach((fallback) => fallback.remove());
    }, true);

    // A swap can bring a new draft table (a READ, a filter or a data refresh) or a new row (a row READ). The
    // writer takes it when htmx inserts it, in the same task, so no input on it comes before (htmx settles it later).
    document.addEventListener('htmx:afterSwap', function (event) {
        pageSwap = false;
        const read = reads.get(event.detail.xhr);
        // The row now shows the draft's choice: a choice after this swap compares with the row.
        if (read?.accepted && read.rowKey) writer.choices.delete(read.rowKey);
        adoptPresentation();
        updateMembersButton();
    });

    document.addEventListener('htmx:afterSettle', function (event) {
        const read = reads.get(event.detail.xhr);
        if (!read?.accepted) return;
        if (!read.rowKey) {
            if (returnsFocus) returnFocus();
            returnsFocus = false;
            return;
        }
        rowByKey(read.rowKey)?.dispatchEvent(new CustomEvent('librenms:row-swapped', { bubbles: true }));
    });

    document.addEventListener('hidden.bs.modal', function (event) {
        if (event.target !== document.querySelector(DIALOG) || !document.getElementById(LOADER_ID)) return;
        returnsFocus = pendingNav !== null;
        returnFocus();
    });

    // Back or Forward can restore this document from the browser's cache, with the draft as it showed it then.
    window.addEventListener('pageshow', function (event) {
        if (event.persisted && document.getElementById(LOADER_ID)) navigate(window.location.href, 'none');
    });

    // Another script can cancel a filter at htmx:configRequest, and htmx then sends nothing and fires no event.
    // The window gets the event after every document listener.
    window.addEventListener('htmx:configRequest', function (event) {
        if (!event.defaultPrevented || !event.detail.elt.matches?.('.sync-filter-form')) return;
        endNavigation(filterEpochs.get(event.detail.triggeringEvent));
    });

    // A READ that gets no answer: a failed row READ shows the tab as it is now, and the page offers to try a
    // failed navigation or filter again. A failed link click goes again; any other READ reads the browser URL.
    ['htmx:responseError', 'htmx:sendError', 'htmx:timeout'].forEach((type) => {
        document.addEventListener(type, function (event) {
            const read = reads.get(event.detail.xhr);
            if (read?.rowKey) {
                readResults();
            } else if ((read?.url || read?.form) && read.navEpoch === navEpoch) {
                oweFailedRead(read.url && read.history === 'push' ? read.url : null);
            }
        });
    });

    window.librenmsSyncDraft = Object.freeze({
        navigate, flush, bumpInputEpoch, reportLeftError, reportNotSent, takesRowAction,
    });
})();
