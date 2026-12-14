// Carry the listing query, not an arbitrary return URL. Keep detail fragments intact.
export function packageHref(href: string | undefined, listingQuery?: string) {
  if (listingQuery === undefined || !href || !/^\/packages\/[^/?#]+(?:#.*)?$/.test(href)) return href;
  const index = href.indexOf('#');
  const path = index < 0 ? href : href.slice(0, index);
  return path + '?list=' + encodeURIComponent(listingQuery) + (index < 0 ? '' : href.slice(index));
}

export function packageRow(name: string) {
  return 'pkg-' + name;
}

export function returnToListing(url: URL, name: string) {
  const query = url.searchParams.get('list');
  if (query === null || (query && !query.startsWith('?'))) return '/';
  const listing = new URL('/', url);
  listing.search = query;
  return '/' + listing.search + '#' + encodeURIComponent(packageRow(name));
}
