document.addEventListener('alpine:init', () => {
  /**
   * Renders the Markdown text of `cotton/markdown_view.html` as HTML.
   *
   * The text stays readable as plain text until this runs, and when it
   * cannot run.
   */
  Alpine.data('markdownView', () => ({
    /** Replaces the plain text with its rendered HTML. */
    init() {
      this.$refs.output.innerHTML = this.toHtml(this.$refs.source.textContent);
      this.$refs.source.hidden = true;
      this.$refs.output.hidden = false;
    },

    /** Converts Markdown to HTML, with headings from `h3` to `h6`. */
    toHtml(text) {
      const converter = new showdown.Converter();
      converter.setFlavor('github');
      converter.setOption('ghMentions', false);
      converter.setOption('noHeaderId', true);
      converter.setOption('tablesHeaderId', false);
      converter.setOption('headerLevelStart', 3);
      // Showdown numbers the two deepest levels h7 and h8, which don't exist.
      return converter.makeHtml(text).replace(/<(\/?)h[78]>/g, '<$1h6>');
    },
  }));
});
