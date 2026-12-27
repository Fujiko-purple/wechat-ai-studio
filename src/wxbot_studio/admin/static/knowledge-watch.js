// Read-only change detection shared by the catalogue and the map. No model or job starts here.
(() => {
  "use strict";
  window.watchKnowledge = ({scope,read,update,fail}) => {
    let before, pending = false, generation = 0;
    const remember = revision => { generation++; before = revision; };
    async function check() {
      const group = scope(), token = generation;
      if (document.hidden || !group || pending || !before) return;
      pending = true;
      try {
        const current = await read(group);
        if (generation !== token || group !== scope() || current.revision === before) return;
        await update(current.revision);
      } catch (err) {
        if (generation === token && group === scope()) fail(err);
      } finally {
        pending = false;
      }
    }
    document.addEventListener("visibilitychange",check);
    window.addEventListener("focus",check);
    window.addEventListener("pageshow",event=>{if(event.persisted)check();});
    window.setInterval(check,20000);
    return remember;
  };
})();
