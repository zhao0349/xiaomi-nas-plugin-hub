export interface Playlist {
  id: number;
  name: string;
  count: number;
  isLibrary: boolean;
}

export interface Playlists {
  libraryId?: number | null;
  playlists: Playlist[];
}

export type LibraryViewState = 'loading' | 'error' | 'empty' | 'populated';

export function resolveSelectedPlaylist(data: Playlists | null, playlistId: number | null): Playlist | undefined {
  return data?.playlists.find(list => list.id === playlistId)
    || data?.playlists.find(list => list.isLibrary)
    || data?.playlists[0];
}

export function resolveLibraryViewState(data: Playlists | null, current: Playlist | undefined, error: string): LibraryViewState {
  if (data === null) return error ? 'error' : 'loading';
  return current ? 'populated' : 'empty';
}
