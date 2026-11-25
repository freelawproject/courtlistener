/**
 * Profile Notes page.
 *
 * Saving or deleting a note changes its row and its tab's count, which are
 * rendered by the server, so the page reloads to show them. The tabs keep the
 * open tab in ?tab=, so the reload comes back to it.
 */
document.addEventListener('alpine:init', () => {
  Alpine.data('notesPage', () => ({
    reload() {
      window.location.reload();
    },
  }));
});
