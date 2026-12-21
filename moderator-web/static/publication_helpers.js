/* Filtering never expands the server-approved catalogue. Shelves are optional. */
globalThis.PublicationChoices = {
 books(catalogue, {shelf='', onlyMeeting=false, original=false}={}) {
  if(!catalogue)return [];
  const canonical=catalogue.original_book;
  const source=original?[{...canonical,has_meeting_chapter:true},...catalogue.books]:catalogue.books;
  const unique=[...new Map(source.map(b=>[b.id,b])).values()];
  return unique.filter(b=>{
   const memberships=b.shelf_ids??catalogue.shelves.filter(s=>s.book_ids.includes(b.id)).map(s=>s.id);
   return (!onlyMeeting||b.has_meeting_chapter)&&
    (!shelf||(shelf==='unshelved'?memberships.length===0:memberships.includes(Number(shelf))));
  }).sort((a,b)=>a.name.localeCompare(b.name,'ru'));
 },
 path(book,chapter,title,shelf=''){return [shelf,book,chapter,title].filter(Boolean).join(' → ');}
};
