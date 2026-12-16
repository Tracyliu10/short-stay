/* Keep the original filter fields as the source of truth. */
window.mountDateRange = function mountDateRange(from, to, label, onChange, english=false){
  if(!from||!to)return;
  const words=english?['Start date','End date','Previous month','Next month','Clear','Cancel','Apply','Su Mo Tu We Th Fr Sa']:
    ['开始日期','结束日期','上个月','下个月','清除','取消','应用','日 一 二 三 四 五 六'];
  const group=document.createElement('div');
  group.className='date-range-filter';
  const caption=document.createElement('span');
  caption.textContent=label;
  const trigger=document.createElement('button');
  trigger.type='button';
  trigger.className='date-range-trigger';
  trigger.setAttribute('aria-haspopup','dialog');
  group.append(caption,trigger);
  const startLabel=from.closest('label'),endLabel=to.closest('label');
  startLabel.before(group);
  from.hidden=to.hidden=true;
  group.append(from,to);
  startLabel.remove();
  endLabel.remove();
  const summary=()=>{
    trigger.textContent=(from.value||words[0])+' – '+(to.value||words[1]);
    trigger.setAttribute('aria-label',label+' '+trigger.textContent);
  };
  summary();
  for(const event of ['input','change'])group.closest('form,.filters')?.addEventListener(event,summary);
  trigger.onclick=()=>{
    const dialog=document.createElement('dialog');
    dialog.className='date-range-dialog';
    dialog.setAttribute('aria-label',label);
    const heading=document.createElement('h3');
    heading.textContent=label;
    const navigation=document.createElement('div');
    navigation.className='date-range-nav';
    const calendar=document.createElement('div');
    calendar.className='date-range-months';
    const endpoints=document.createElement('div');
    endpoints.className='date-range-endpoints';
    const footer=document.createElement('div');
    footer.className='date-range-actions';
    const button=(parent, text, action, aria)=>{
      const element=document.createElement('button');
      element.type='button';element.textContent=text;element.onclick=action;
      if(aria)element.setAttribute('aria-label',aria);
      parent.append(element);
      return element;
    };
    let start=from.value,end=to.value,choosingEnd=false;
    const anchor=new Date((start||end||new Date().toISOString().slice(0,10))+'T00:00:00Z');
    let month=new Date(Date.UTC(anchor.getUTCFullYear(),anchor.getUTCMonth(),1));
    const monthAt=offset=>new Date(Date.UTC(month.getUTCFullYear(),month.getUTCMonth()+offset,1));
    const beginInput=document.createElement('input');
    const endInput=document.createElement('input');
    for(const [index,element] of [beginInput,endInput].entries()){
      element.type='date';
      element.setAttribute('aria-label',words[index]);
      element.onchange=()=>{
        start=beginInput.value;end=endInput.value;
        if(start&&end&&end<start)[start,end]=[end,start];
        const picked=element.value;
        if(picked){
          const date=new Date(picked+'T00:00:00Z');
          month=new Date(Date.UTC(date.getUTCFullYear(),date.getUTCMonth(),1));
        }
        choosingEnd=false;
        draw();
      };
      endpoints.append(element);
    }
    const draw=()=>{
      beginInput.value=start;endInput.value=end;
      calendar.replaceChildren();
      for(let offset=0;offset<2;offset++){
        const first=monthAt(offset);
        const pane=document.createElement('section');
        const title=document.createElement('h4');
        title.textContent=new Intl.DateTimeFormat(english?'en-AU':'zh-CN',{year:'numeric',month:'long',timeZone:'UTC'}).format(first);
        const grid=document.createElement('div');
        grid.className='date-range-days';
        for(const day of words[7].split(' ')){
          const text=document.createElement('span');text.textContent=day;grid.append(text);
        }
        for(let pad=0;pad<first.getUTCDay();pad++)grid.append(document.createElement('span'));
        const last=new Date(Date.UTC(first.getUTCFullYear(),first.getUTCMonth()+1,0)).getUTCDate();
        for(let day=1;day<=last;day++){
          const iso=new Date(Date.UTC(first.getUTCFullYear(),first.getUTCMonth(),day)).toISOString().slice(0,10);
          const choice=button(grid,String(day),()=>{
            if(!choosingEnd){start=iso;end='';choosingEnd=true}
            else{end=iso;if(end<start)[start,end]=[end,start];choosingEnd=false}
            draw();
            calendar.querySelector('[data-day="'+iso+'"]')?.focus();
          },iso);
          choice.dataset.day=iso;
          choice.classList.toggle('in-range',Boolean(start&&end&&iso>=start&&iso<=end));
          choice.setAttribute('aria-pressed',String(iso===start||iso===end));
        }
        pane.append(title,grid);calendar.append(pane);
      }
    };
    button(navigation,'‹',()=>{month=monthAt(-1);draw()},words[2]);
    button(navigation,'›',()=>{month=monthAt(1);draw()},words[3]);
    const commit=()=>{
      from.value=start;to.value=end;
      summary();dialog.close();onChange();
    };
    button(footer,words[4],()=>{start=from.defaultValue||'';end=to.defaultValue||'';commit()});
    button(footer,words[5],()=>dialog.close());
    button(footer,words[6],commit);
    dialog.append(heading,endpoints,navigation,calendar,footer);
    document.body.append(dialog);
    dialog.addEventListener('close',()=>{dialog.remove();if(trigger.isConnected)trigger.focus()},{once:true});
    draw();
    dialog.showModal();
  };
};
const dateRangeStyle=document.createElement('style');
dateRangeStyle.textContent=`
.date-range-filter{display:flex;align-items:center;gap:7px;min-width:0}
.date-range-filter .date-range-trigger{white-space:nowrap;max-width:100%;min-height:36px}
.date-range-filter input[hidden]{display:none}
.date-range-trigger::after{content:" ▾";color:#487471}
.date-range-dialog{width:min(610px,94vw);max-height:90vh;overflow:auto;padding:16px;color:#152e31;background:white;border:1px solid #9ab6b3;border-radius:12px}
.date-range-dialog::backdrop{background:#152e3155}
.date-range-dialog h3,.date-range-dialog h4{margin:0 0 8px}
.date-range-endpoints{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px}.date-range-endpoints input{min-width:0;max-width:100%}
.date-range-nav,.date-range-actions{display:flex;justify-content:flex-end;gap:8px}
.date-range-months{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin:10px 0}
.date-range-months section{margin:0;padding:0}
.date-range-days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:2px;text-align:center}
.date-range-days button{padding:4px 0;min-height:32px;border:0}
.date-range-days button.in-range{background:#e0efeb}
.date-range-days button[aria-pressed=true]{background:#006d60;color:white}
@media(max-width:700px){.date-range-filter{grid-column:1/-1;display:grid;grid-template-columns:minmax(0,1fr);gap:4px}.date-range-trigger{justify-self:start}.date-range-months{grid-template-columns:minmax(0,1fr)}}
`;
document.head.append(dateRangeStyle);
