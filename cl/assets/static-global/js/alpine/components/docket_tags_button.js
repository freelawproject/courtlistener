document.addEventListener('alpine:init', () => {
  /**
   * Tags button of the docket page, for `cotton/docket_tags_button.html`.
   *
   * Connects the combobox to the REST API: searches the user's tags for it,
   * applies and removes them on the docket named by `data-docket`, and creates
   * the ones that don't exist yet. A choice that can't be saved is undone and
   * its error shown.
   */
  Alpine.data('docketTagsButton', () => {
    const TAG_NAME = /^[a-z0-9-]+$/;
    // Settles when every request made so far has finished.
    let queue = Promise.resolve();
    // Names of the tags being created; choosing to create one of them again does nothing.
    const creating = new Set();
    // Latest choice for each tag that hasn't had its turn yet, keyed by tag id.
    const pending = new Map();

    /** Calls the API and returns the parsed response. Throws on failure, with the HTTP `status` and, when the API gave one, its answer in `body`. */
    const callApi = async (url, { method = 'GET', csrfToken, body, signal } = {}) => {
      const response = await fetch(url, {
        method,
        headers: csrfToken && { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
        body: body && JSON.stringify(body),
        signal,
      });
      if (response.status === 204) return null;
      const data = await response.json().catch(() => null);
      if (response.ok) return data;
      const error = new Error(`HTTP ${response.status}`);
      error.status = response.status;
      error.body = data;
      throw error;
    };

    return {
      // Id of the DocketTag applying each tag, keyed by tag id.
      associations: {},
      errorMessage: '',

      /** Loads the associations the template rendered. */
      init() {
        const script = this.$el.querySelector(':scope > template[data-associations]').content.querySelector('script');
        this.associations = JSON.parse(script.textContent);
      },

      /** Runs when the popover opens or closes: moves focus to the search input on open and drops the error on close. */
      toggled(event) {
        if (event.newState === 'open') event.target.querySelector('[role="combobox"]').focus();
        else this.errorMessage = '';
      },

      /** Drops the error once the user edits the search text. */
      clearError() {
        this.errorMessage = '';
      },

      /** Closes the popover from Escape, which returns focus to the button. Leaves it open while an input method is composing. */
      close(event) {
        if (!event.isComposing) this.$el.hidePopover();
      },

      /**
       * Closes the popover when focus moves outside the component, so it never
       * covers the next focused element. A null relatedTarget is ignored:
       * Safari doesn't focus buttons on click.
       */
      closeOnFocusOut(event) {
        if (event.relatedTarget && !this.$root.contains(event.relatedTarget)) this.$refs.popover.hidePopover();
      },

      /** Answers the combobox's search with a page of the user's tags whose name starts with the typed text. */
      async search({ detail }) {
        const { tagsUrl, user, errorMessageDefault } = this.$root.dataset;
        const params = new URLSearchParams({
          user,
          name__istartswith: detail.query,
          order_by: 'name',
          fields: 'id,name',
          page: detail.page,
        });
        try {
          const page = await callApi(`${tagsUrl}?${params}`, { signal: detail.signal });
          const options = page.results.map((tag) => ({ value: tag.id, label: tag.name }));
          detail.respond(options, { hasMore: Boolean(page.next) });
        } catch (error) {
          if (error.name !== 'AbortError') detail.fail(error.body?.detail ?? errorMessageDefault);
        }
      },

      /** Applies the selected tag to the docket. */
      attach({ detail }) {
        this.choose(detail, true);
      },

      /** Removes the deselected tag from the docket. */
      detach({ detail }) {
        this.choose(detail, false);
      },

      /** Records whether the tag should end up applied, replacing a choice for it that is still waiting, and queues its save. */
      choose({ option, undo }, applied) {
        this.errorMessage = '';
        pending.set(option.value, { applied, undo });
        this.save(() => this.sync(option.value));
      },

      /**
       * Sends the request that brings the docket to the latest choice for the
       * tag, or none when it is already there. A tag to remove that is already
       * gone counts as removed. A failure undoes the choice and throws, unless
       * a newer choice for the tag is waiting.
       */
      async sync(tag) {
        const { docket, docketTagsUrl, csrfToken } = this.$root.dataset;
        const choice = pending.get(tag);
        // An earlier turn already took the latest choice.
        if (!choice) return;
        pending.delete(tag);
        const association = this.associations[tag];
        if (choice.applied === (association !== undefined)) return;
        try {
          if (choice.applied) {
            const created = await callApi(docketTagsUrl, { method: 'POST', csrfToken, body: { tag, docket: Number(docket) } });
            this.associations[tag] = created.id;
            return;
          }
          await callApi(`${docketTagsUrl}${association}/`, { method: 'DELETE', csrfToken }).catch((error) => {
            if (error.status !== 404) throw error;
          });
          delete this.associations[tag];
        } catch (error) {
          if (pending.has(tag)) return;
          choice.undo();
          throw error;
        }
      },

      /** Creates a tag named as typed and selects it, which applies it. Does nothing while a tag of that name is being created. */
      create({ detail }) {
        const { tagsUrl, csrfToken, errorMessageInvalidName } = this.$root.dataset;
        this.errorMessage = '';
        if (!TAG_NAME.test(detail.label)) {
          this.errorMessage = errorMessageInvalidName;
          return;
        }
        if (creating.has(detail.label)) return;
        creating.add(detail.label);
        this.save(async () => {
          try {
            const tag = await callApi(tagsUrl, { method: 'POST', csrfToken, body: { name: detail.label } });
            detail.add({ value: tag.id, label: tag.name });
          } finally {
            creating.delete(detail.label);
          }
        });
      },

      /** Runs a request after the ones before it. If it fails, shows the API's message about the request or the tag's name, or the default one. */
      save(request) {
        const { errorMessageDefault } = this.$root.dataset;
        queue = queue.then(async () => {
          try {
            await request();
          } catch (error) {
            console.error('Could not save the tags:', error);
            this.errorMessage = error.body?.detail ?? error.body?.name?.[0] ?? errorMessageDefault;
          }
        });
      },
    };
  });
});
