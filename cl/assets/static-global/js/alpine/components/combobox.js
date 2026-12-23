document.addEventListener('alpine:init', () => {
  /**
   * Combobox for `cotton/combobox.html`, on top of the Alpine UI combobox.
   * Adds chips, a create option, a clear button, a mode without typing and
   * options searched by the page. Reports changes with events that the
   * Component Library documents.
   */
  Alpine.data('combobox', () => {
    // Selection as of the last events dispatched.
    let previous = [];
    // Last text typed; outlives `query`, which empties when the list closes.
    let typed = '';
    // Value of the option that creates the typed text; no real option can carry it.
    const CREATE_VALUE = Symbol('create');
    /** An option reduced to its value and label. */
    const plain = ({ value, label }) => ({ value, label });

    // Remote
    // Value of the option that asks for the next page.
    const MORE_VALUE = Symbol('more');
    // Aborts the remote search in progress when a newer one starts.
    let controller = null;
    // Text of the last remote search asked for; null before the first.
    let searchedQuery = null;
    // Text of the remote search whose options are listed.
    let listedQuery = '';
    const afterPause = Alpine.debounce((search) => search(), 300);

    return {
      options: [],
      initialSelection: null,
      multiple: false,
      creatable: false,
      query: '',
      // Option being removed from its chip, still shown as one, and its place among the chips.
      leaving: null,
      // Option last removed from its chip, for the status message; null once the user types.
      removed: null,
      createOption: { value: CREATE_VALUE, label: '' },

      // Remote
      remote: false,
      moreOption: { value: MORE_VALUE, label: '' },
      focused: false,
      loading: false,
      loadingMore: false,
      searchError: '',
      hasMore: false,
      page: 1,

      /** Loads the options and the initial selection the template rendered. */
      init() {
        const script = this.$el.querySelector(':scope > template[data-options]').content.querySelector('script');
        const options = JSON.parse(script.textContent) ?? [];
        this.options = options.map(plain);
        this.multiple = this.$el.hasAttribute('multiple');
        this.creatable = 'creatable' in this.$el.dataset;
        this.remote = 'remote' in this.$el.dataset;
        const selected = this.options.filter((_, index) => options[index].selected);
        this.initialSelection = this.multiple ? selected : (selected[0] ?? null);
        previous = selected.slice(0, this.multiple ? undefined : 1).map(plain);
      },

      // Selection: chips, the clear button, the create option and the events.

      /** The value a form submits for the single selection; empty when there is none. */
      get formValue() {
        return this.$combobox.value?.value ?? '';
      },

      /** The text the field shows for the single selection. */
      displayLabel(option) {
        return option?.label ?? '';
      },

      /** Empties the single selection and the input from the clear button, and moves focus to the input. */
      clear() {
        this.select([]);
        this.$refs.__input.value = '';
        this.query = '';
        this.$refs.__input.focus();
      },

      /** Runs as an effect on the area holding the chips and the input: after the selection changes, scrolls it to its end, where the input is. */
      showInput() {
        const area = this.$el;
        if (!this.$combobox.value.length) return;
        this.$nextTick(() => {
          area.scrollTop = area.scrollHeight;
        });
      },

      /** The options shown as chips: the selection, plus the one being removed from its chip until focus has left it. */
      get chips() {
        const chips = [...this.$combobox.value];
        if (this.leaving) chips.splice(this.leaving.index, 0, this.leaving.option);
        return chips;
      },

      /** The accessible name of a chip's remove button. */
      removeLabel(option) {
        return `Remove ${option.label}`;
      },

      /** Deselects an option from its chip, announces it and moves focus to the input. */
      remove(option) {
        const selection = this.$combobox.value;
        const index = selection.findIndex((selected) => selected.value === option.value);
        if (index === -1) return;
        selection.splice(index, 1);
        this.leaving = { option, index };
        this.removed = option;
        // The chip outlives the redraw of the list, so focus goes from its button straight to an input whose list is up to date.
        this.$nextTick(() => {
          this.$refs.__input.focus();
          this.leaving = null;
        });
      },

      /** Replaces the selection with the options of the given values; only the first counts without `multiple`. */
      select(options) {
        const own = options.map((option) => this.options.find((other) => other.value === option.value) ?? option);
        if (this.multiple) this.$combobox.value.splice(0, Infinity, ...own);
        else this.$data.__value = own[0] ?? null;
      },

      /** Selects or deselects an option without dispatching events. */
      setSelected(option, selected) {
        const others = previous.filter((other) => other.value !== option.value);
        previous = selected ? [...(this.multiple ? others : []), option] : others;
        this.select(previous);
      },

      /**
       * Runs as an effect: reads the selection so any change to it re-runs
       * this, then reports the change once the current update has finished.
       */
      trackSelection() {
        const selection = [].concat(this.$combobox.value ?? []).map(plain);
        queueMicrotask(() => this.reportSelection(selection));
      },

      /** Dispatches the events for the difference between `selection` and the last one reported. */
      reportSelection(selection) {
        // The plugin still needs the clicked row in its next tick, so rows that act are handled after it.
        const action = selection.find((option) => option.value === CREATE_VALUE || option.value === MORE_VALUE);
        if (action) {
          this.select(previous);
          this.$nextTick(() => (action.value === CREATE_VALUE ? this.create() : this.loadMore()));
          return;
        }
        const isMissingFrom = (list) => (option) => !list.some((other) => other.value === option.value);
        const added = selection.filter(isMissingFrom(previous));
        const removed = previous.filter(isMissingFrom(selection));
        previous = selection;
        added.forEach((option) =>
          this.$dispatch('combobox-add', { option, undo: () => this.setSelected(option, false) })
        );
        removed.forEach((option) =>
          this.$dispatch('combobox-remove', { option, undo: () => this.setSelected(option, true) })
        );
        if (added.length) this.clearQuery();
      },

      /** Whether the typed text can become a new option: it matches no label, ignoring case, and no value. */
      get canCreate() {
        const query = this.query.trim();
        if (!this.creatable || query === '' || this.loading) return false;
        const lowered = query.toLowerCase();
        return !this.options.some((option) => option.label.trim().toLowerCase() === lowered || option.value === query);
      },

      /** Handles the create option: dispatches the event and, unless cancelled, selects a new option. */
      create() {
        const label = typed.trim();
        this.clearQuery();
        const add = (given) => {
          const option = plain(given);
          if (!this.options.some((other) => other.value === option.value)) this.options.push(option);
          this.select(this.multiple ? [...previous, option] : [option]);
        };
        if (this.$dispatch('combobox-create', { label, add })) add({ value: label, label });
      },

      // Search: filtering by the typed text.

      /** The options listed: those whose label contains the typed text, ignoring case, or all of them when remote. */
      get filteredOptions() {
        const query = this.query.trim().toLowerCase();
        if (!query || this.remote) return this.options;
        return this.options.filter((option) => option.label.toLowerCase().includes(query));
      },

      /** Whether the list has nothing to offer for the typed text. */
      get isEmpty() {
        return this.filteredOptions.length === 0 && !this.canCreate && !this.loading && !this.searchError;
      },

      /** What screen readers are told: that an option was removed from its chip, while it stays deselected, or else the outcome of the search. */
      get statusMessage() {
        const removed = this.removed;
        if (removed && !this.$combobox.value.some((selected) => selected.value === removed.value)) return `${removed.label} removed.`;
        return this.searchResultsMessage;
      },

      /** What screen readers are told while the user searches: how many options match the typed text, or that none do. */
      get searchResultsMessage() {
        if (this.loading) return 'Loading…';
        if (this.searchError) return this.searchError;
        if (this.query.trim() === '') return '';
        const count = this.filteredOptions.length;
        if (count === 0) return this.canCreate ? '' : 'No results.';
        return count === 1 ? '1 result.' : `${count} results.`;
      },

      /** Follows the input's text however it was entered: filters by it, opens the list and clears the single selection once the text is deleted. */
      followInput() {
        typed = this.query = this.$refs.__input.value;
        this.removed = null;
        this.$data.__open();
        if (!this.multiple && this.query === '') this.select([]);
      },

      /** Runs as an effect on the input of an `inline` combobox: reports its list, which is always shown, as expanded whenever the plugin reports it as collapsed. */
      reportExpanded() {
        if (!this.$combobox.isOpen) this.$el.setAttribute('aria-expanded', 'true');
      },

      /** Runs as an effect: a closed list forgets the typed text, so it reopens unfiltered. */
      clearQueryWhenClosed() {
        if (!this.$combobox.isOpen) this.query = '';
      },

      /** Shows every option again. With chips, also empties the input. */
      clearQuery() {
        if (this.multiple) this.$refs.__input.value = '';
        this.query = '';
      },

      // Without search (`searchable` off): the input only opens the list and picks from it.

      /** Rejects text entered in the input of a combobox that isn't searchable. */
      blockTyping(event) {
        event.preventDefault();
      },

      /** Puts back the input's own text, discarding what an input method composed in a combobox that isn't searchable. */
      restoreInput() {
        this.$refs.__input.value = this.multiple ? '' : this.displayLabel(this.$combobox.value);
      },

      /** Opens or closes the list from a click on the input of a combobox that isn't searchable. */
      toggleList() {
        if (this.$combobox.isOpen) this.$data.__close();
        else this.$data.__open();
      },

      /** Opens a closed list from Enter or Space when the combobox isn't searchable, before the plugin handles the key. */
      openIfClosed(event) {
        if (this.$combobox.isOpen) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        this.$data.__open();
      },

      /** Selects the highlighted option as a click on it would; Space does this when the combobox isn't searchable. */
      selectActive() {
        this.$data.__context.activeEl()?.click();
      },

      /** Highlights the first option starting with the characters typed in quick succession when the combobox isn't searchable. */
      typeahead(event) {
        if (event.key.length !== 1 || event.key === ' ' || event.ctrlKey || event.metaKey || event.altKey) return;
        this.$data.__open();
        const context = this.$data.__context;
        const key = context.searchKey(event.key.toLowerCase());
        if (key) context.activateAndScrollToKey(key, true);
      },

      // Remote (`remote`): options searched and paginated by the page through `combobox-search`.

      /** Whether the list has the row that asks for the next page; it stays while that page loads. */
      get canLoadMore() {
        return this.hasMore && (!this.loading || this.loadingMore);
      },

      /** The text of the row that asks for the next page. */
      get moreLabel() {
        return this.loadingMore ? 'Loading…' : 'Load more';
      },

      /** Whether a new search, as opposed to a next page, is in progress. */
      get isSearching() {
        return this.loading && !this.loadingMore;
      },

      /** Notes that focus is inside the remote combobox. */
      focusEntered() {
        this.focused = true;
      },

      /** Notes that focus has left the remote combobox. */
      focusLeft(event) {
        if (!this.$el.contains(event.relatedTarget)) this.focused = false;
      },

      /** Runs as an effect on a remote combobox in use: drops the search in progress when the typed text changes and starts a new one once the user pauses. */
      searchWhenNeeded() {
        const query = this.query.trim();
        if (!(this.focused || this.$combobox.isOpen) || query === searchedQuery) return;
        searchedQuery = query;
        controller?.abort();
        controller = null;
        this.loading = true;
        this.loadingMore = false;
        afterPause(() => query === searchedQuery && this.search(query, 1));
      },

      /** Dispatches `combobox-search` for a page of `query`, replacing any search in progress. */
      search(query, page) {
        controller?.abort();
        const current = (controller = new AbortController());
        listedQuery = query;
        this.loading = true;
        this.loadingMore = page !== 1;
        this.searchError = '';
        const unlessReplaced =
          (settle) =>
          (...answer) => {
            if (controller !== current) return;
            this.loading = this.loadingMore = false;
            settle(...answer);
          };
        this.$dispatch('combobox-search', {
          query,
          page,
          signal: current.signal,
          respond: unlessReplaced((options, { hasMore = false } = {}) => {
            const fresh = options.map(plain);
            const kept = page === 1 ? [] : this.options;
            if (page !== 1) this.highlightRow(kept.length);
            this.options = [...kept, ...fresh.filter((option) => !kept.some((other) => other.value === option.value))];
            this.page = page;
            this.hasMore = hasMore;
          }),
          fail: unlessReplaced((message) => {
            this.searchError = message;
            if (page !== 1) return;
            this.options = [];
            this.hasMore = false;
          }),
        });
      },

      /** Highlights the option at `index` once the plugin has registered the options about to be added, holding the list's scroll position until then. */
      highlightRow(index) {
        const list = this.$refs.__options;
        const position = list.scrollTop;
        const hold = () => (list.scrollTop = position);
        list.addEventListener('scroll', hold);
        this.$nextTick(() =>
          setTimeout(() => {
            list.removeEventListener('scroll', hold);
            const context = this.$data.__context;
            const row = list.querySelectorAll('[role="option"]')[index];
            const item = context.items.find((other) => other.el === row);
            if (item) context.activateAndScrollToKey(item.key);
          })
        );
      },

      /** Handles the "Load more" option: keeps the list open on the search it lists and asks for its next page. */
      loadMore() {
        if (this.loadingMore) return;
        this.removed = null;
        // Choosing the option closed a single-select's list and put the selection's label in its input.
        searchedQuery = this.query = listedQuery;
        if (this.multiple || listedQuery) this.$refs.__input.value = listedQuery;
        this.$data.__open();
        this.search(listedQuery, this.page + 1);
      },
    };
  });
});
