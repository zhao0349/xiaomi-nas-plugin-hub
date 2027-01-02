/** Own one QR session across the asynchronous create / poll / cancel requests. */
export class BindingAttempt {
  private readonly lifetime = new AbortController();
  private id = '';
  private cancellation?: Promise<boolean>;

  constructor(private readonly cancelRemote: (id: string) => Promise<unknown>) {}

  get signal() { return this.lifetime.signal; }

  attach(id: string) {
    this.id = id;
    if (!this.signal.aborted) return true;
    // Creation may return after the settings pane was closed.
    void this.cancel();
    return false;
  }

  finish() {
    this.id = ''; // A terminal response needs no remote cancellation.
    this.lifetime.abort();
  }

  cancel(): Promise<boolean | null> {
    this.lifetime.abort(); // Ignore an already in-flight poll immediately.
    if (!this.id) return Promise.resolve(null); // No QR session was presented to the user.
    this.cancellation ??= this.cancelRemote(this.id).then(() => true, () => false);
    return this.cancellation;
  }
}
