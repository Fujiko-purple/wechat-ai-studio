// All records and statements in this fixture are fictional. No access to saved views or chat.
(() => {
  "use strict";
  const topics = [
    {id:"ink", name:"共创写作", color:"#7451c9", tint:"#efe9ff", icon:"book", description:"接力故事、角色与世界观"},
    {id:"play", name:"游戏开发", color:"#067f79", tint:"#def5ef", icon:"game", description:"原型、关卡与联机测试"},
    {id:"meet", name:"群内活动", color:"#b65c1c", tint:"#fff0da", icon:"calendar", description:"读稿、线下聚会与试玩"},
    {id:"words", name:"群内用语", color:"#3967c8", tint:"#e5eeff", icon:"records", description:"暗号、习惯说法与适用场景"},
  ];
  const src = (by, date, text, state="确认") => ({by,date,text,state});
  const entry = (id, title, kind, themes, summary, sources, status="已核对") =>
    ({id,title,kind,topics:themes.split(" "),summary,sources,status});
  const items = [
    entry("story","纸灯手记","合写作品","ink","一群人轮流写下的渡口故事。游戏《纸灯镇》的早期设定就出自这里。",[
      src("南柯","11.02","手记还是一人续一段，从渡口那盏纸灯开始写。"),
      src("阿澈","11.21","我们做的《纸灯镇》借用了《纸灯手记》的故事背景。","补充")]),
    entry("keeper","守灯人","故事人物","ink","夜里守着渡口纸灯的人。钟响三次，他才会把船放行。",[
      src("竹青","11.05","守灯人不负责撑船，等钟楼响过三次，他才解开缆绳。")]),
    entry("prop","蓝灯道具","场景设定","ink play","故事里，蓝灯亮起代表夜航开始。制作组把它做成了游戏里开船前的信号。",[
      src("南柯","11.08","写渡口夜航的时候，蓝灯一亮，船就要开了。"),
      src("阿澈","11.24","夜航这盏蓝灯也放进游戏，大家用它当开测的暗号怎么样？","补充")]),
    entry("relay","续写接力","创作安排","ink meet","《纸灯手记》第二棒由竹青接手，第三棒交给乌梅。",[
      src("南柯","11.12","第二棒原来约的是桑田。","已更正"),
      src("竹青","11.13","我替桑田接第二棒，写完交给乌梅，主编确认了。")],"已修订"),

    entry("game","纸灯镇","游戏项目","play","改编自《纸灯手记》的合作解谜游戏。本轮先做渡口和钟楼两处场景。",[
      src("阿澈","11.21","我们做的《纸灯镇》借用了《纸灯手记》的故事背景。"),
      src("麦芽","11.23","首轮联机先测渡口和钟楼这两关。","补充")]),
    entry("gate","钟楼红门","关卡机制","play","两名玩家同时按住门侧机关，第三人敲钟。换房主时红门状态需要重置。",[
      src("麦芽","12.03","两个人踩住门边机关，第三个人敲一下钟，红门才会开。"),
      src("阿澈","12.06","换房主要重置门锁状态，补丁已经打了。","补充")]),
    entry("test","联机测试","测试计划","play meet","本轮重点复测钟楼红门。原房主离队后，由新房主接管并重新开门。",[
      src("阿澈","12.06","这次联机就测一件事，换房主后红门还能不能重新打开。"),
      src("麦芽","12.09","今晚亮蓝灯，我在钟楼等你们测红门。","补充")]),
    entry("feedback","反馈方式","测试流程","play","外测表格已锁定，本轮截图和复现步骤直接发给麦芽。",[
      src("阿澈","12.01","外测反馈先填紫色表格。","已更正"),
      src("麦芽","12.09","表格锁住了，这轮外测和联机测试都把截图和复现步骤直接发给我。")],"已修订"),

    entry("reading","周五读稿会","每周活动","meet ink","周五晚八点读《纸灯手记》的新稿，集合通知单独发出。",[
      src("南柯","12.04","周五晚八点，读一下这次接力写出来的新稿。"),
      src("阿澈","12.07","更正一下，蓝灯只用来叫大家测《纸灯镇》，读稿会另发通知。","补充")]),
    entry("stage","现场配音","活动安排","meet","守灯人的台词计划在读稿会上现场试音，配音人选还没有确认。",[
      src("乌梅","12.06","读稿会那天先试一段守灯人的台词吧，还不知道谁来念。","待核实")],"待核实"),
    entry("deadline","交稿日","活动节点","meet ink","周四傍晚前把接力稿交给主编，周五读稿会上使用统一排版的版本。",[
      src("竹青","12.02","周四傍晚之前交给主编，这样周五读稿会就能看排好版的稿子。")]),
    entry("night","冬季试玩夜","活动计划","meet play","冬季试玩夜拟在周六举行，具体时间等联机测试结束后再定。",[
      src("麦芽","12.10","试玩夜要不就周六吧？还是等联机测试结束再敲时间。","待核实")],"待核实"),

    entry("signal","蓝灯暗号","群内约定","words play","群里发蓝灯，表示《纸灯镇》开放联机测试。读稿会另发通知。",[
      src("南柯","12.05","下次读稿会，咱们发盏蓝灯就算集合吧。","已更正"),
      src("阿澈","12.07","更正一下，蓝灯只用来叫大家测《纸灯镇》，读稿会另发通知。"),
      src("麦芽","12.09","今晚亮蓝灯，我在钟楼等你们测红门。","补充")],"已修订"),
    entry("kite","放风筝","项目用语","words play","制作组把试玩包发给群外测试员时叫“放风筝”，和群内联机测试分开进行。",[
      src("阿澈","12.08","说放风筝是把试玩包发到外面去测，群里自己联机才亮蓝灯。")]),
    entry("ring","摇铃","关卡口令","words","钟楼关卡里喊“摇铃”，是让最后一个玩家敲钟。",[
      src("麦芽","12.09","钟楼这儿喊摇铃，意思就是最后那个队友去敲钟。")]),
    entry("ticket","领船票","活动用语","words meet","试玩夜确认参加叫“领船票”。目前有人建议把它也用于读稿会，尚未确定。",[
      src("南柯","12.09","试玩夜报名就叫领船票吧。"),
      src("乌梅","12.10","以后读稿会报名也用领船票这个说法吗？","待核实")],"待核实"),
  ];
  // Labels are read from → to. A link describes the example, not a confidence score.
  const links = [
    ["story","keeper","登场人物"],["story","prop","场景道具"],["story","relay","创作方式"],
    ["keeper","prop","守护"],["story","game","改编为"],["relay","deadline","交付节点"],
    ["game","gate","包含关卡"],["game","test","测试安排"],["test","gate","复测"],
    ["test","feedback","提交反馈"],["feedback","kite","用于外测"],["gate","ring","通关口令"],
    ["reading","stage","安排试音"],["deadline","reading","交付新稿"],
    ["signal","prop","源于"],["signal","test","用于召集"],["signal","reading","已不适用","past"],
    ["signal","kite","区别于"],["night","ticket","报名用语"],
    ["night","test","等待完成"],["game","kite","外测用语"],
  ].map(([from,to,label,type="direct"])=>({from,to,label,type}));
  // The overview uses the same IDs as the other sketches. A filtered view reflows around the selection.
  const places = {
    story:[.213,.215],keeper:[.097,.307],prop:[.336,.33],relay:[.357,.13],
    game:[.744,.204],gate:[.895,.224],test:[.666,.339],feedback:[.837,.362],
    reading:[.336,.674],stage:[.111,.726],deadline:[.225,.847],night:[.38,.865],
    signal:[.50,.487],kite:[.662,.67],ring:[.869,.747],ticket:[.633,.864],
  };
  const headings = [[.146,.087],[.665,.088],[.147,.612],[.845,.616]];
  const portrait = {
    story:[.176,.201],keeper:[.135,.331],prop:[.365,.355],relay:[.366,.14],
    game:[.785,.196],gate:[.63,.114],test:[.64,.308],feedback:[.871,.355],
    reading:[.329,.646],stage:[.135,.747],deadline:[.165,.896],night:[.39,.841],
    signal:[.5,.48],kite:[.674,.646],ring:[.855,.759],ticket:[.681,.886],
  };
  const smallHeadings = [[.165,.067],[.827,.059],[.16,.579],[.837,.579]];
  const orbits = [
    "M49 105 C75 23 215 22 326 56 S461 210 376 244 Q241 287 103 250 Q13 219 49 105Z",
    "M585 77 C640 4 903 25 949 96 C1017 197 909 290 796 281 Q571 262 572 188 Q550 124 585 77Z",
    "M63 427 Q125 336 307 379 Q399 391 446 525 C488 634 138 616 75 536 Q25 495 63 427Z",
    "M619 400 Q696 363 835 364 C987 363 989 527 843 571 Q731 610 636 599 C519 590 558 430 619 400Z"
  ];
  const bends={"relay-deadline":.093, "story-game":-.083, "night-test":.138, "game-kite":-.079,
    "gate-ring":-.083, "signal-reading":.021, "signal-test":-.035, "signal-prop":.023, "signal-kite":-.023};
  for(const t of topics) items.find(i=>i.topics[0]===t.id).lead=true;
  Object.assign(items.find(i=>i.id==="signal"), {focus:true,icon:"bulb"});
  const layout={places, portrait, headings, smallHeadings, orbits, bends};
  window.atlasDemo = {topics,items,links,layout};
})();
