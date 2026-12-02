document.addEventListener('alpine:init', () => {
  /**
   * Guards the htmx requests made inside a section that swaps itself, such
   * as a table whose rows post and get the section back.
   *
   * Failed requests are relayed as the window event named in
   * `data-error-event`, so a toast elsewhere on the page can report them.
   * Requests made outside the section, like tab navigation, are not relayed.
   *
   * A response without the section's id is loaded in full instead of
   * swapping in nothing: an expired session answers with the login page.
   * It reloads the current page rather than following the request, since
   * the request may have been a POST.
   */
  Alpine.data('htmxSection', () => ({
    relayError() {
      this.$dispatch(this.$root.dataset.errorEvent);
    },
    checkSwap(event) {
      if (!event.detail.shouldSwap) return;
      const page = new DOMParser().parseFromString(event.detail.serverResponse, 'text/html');
      if (page.getElementById(this.$root.id)) return;
      event.detail.shouldSwap = false;
      window.location.reload();
    },
  }));
});
