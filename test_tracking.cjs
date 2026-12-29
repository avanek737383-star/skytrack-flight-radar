const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const elements=new Map(),listeners={};
const document={getElementById(id){if(!elements.has(id))elements.set(id,{innerText:'',value:'',style:{},handlers:{},classList:{add(){},remove(){}},addEventListener(e,cb){this.handlers[e]=cb;}});return elements.get(id);},addEventListener(){}};
function group(){return {addTo(){return this;},removeLayer(){}};}
const rotor={style:{}},fakeUserMarker={getElement:()=>({querySelector:()=>rotor}),setLatLng(p){this.pos=p;}};
const fakeMap={removeLayer(){},getZoom:()=>9,getBounds:()=>({getSouth:()=>40,getWest:()=>-87,getNorth:()=>45,getEast:()=>-83}),flyTo(){}};
let gpsCallback,response={},requests=[];
const ctx=vm.createContext({document,window:{screen:{orientation:{angle:0}},addEventListener(e,cb){listeners[e]=cb;},removeEventListener(){}},
 navigator:{geolocation:{watchPosition(cb){gpsCallback=cb;}}},console,AbortController,Date,setTimeout,clearTimeout,setInterval:(...a)=>{const h=setInterval(...a);h.unref();return h;},clearInterval,requestAnimationFrame(){},
 fakeMap,fakeUserMarker,L:{layerGroup:group,divIcon:o=>o,marker:()=>({addTo(){return this;},on(){},off(){},setLatLng(){},getElement(){return null;}}),polyline(p){return {points:p,addTo(){return this;},setLatLngs(p){this.points=p;},getLatLngs(){return this.points;}};},circleMarker(){return {addTo(){return this;},bindTooltip(){return this;}};}},
 fetch:async(url)=>{requests.push(url);return {ok:true,json:async()=>url.includes('/api/track')?{path:[[41,-86],[41.5,-85.5]]}:response};}});
const path=fs.existsSync(__dirname+'/static/index.html')?'/static/index.html':'/index.html';
const html=fs.readFileSync(__dirname+path,'utf8');
assert(!html.includes('>OPEN RADAR<'));assert(!html.includes('btn-force-reload'));assert(!html.includes('btn-manual-poll'));
vm.runInContext(html.match(/<script>\s*([\s\S]*?)<\/script>/)[1],ctx);
assert(html.includes('grid-template-columns: 1fr 1fr 1fr'),'three-way header split');assert(html.indexOf('id="stat-count"')<html.indexOf('id="btn-enable-compass"'),'compass right of timer');assert(html.includes('padding-right: 68px'),'sun reserve kept on phone');
assert.equal(vm.runInContext('formatAge(2.64)',ctx),'2.6s');assert.equal(vm.runInContext('formatAge(9.96)',ctx),'10s');
assert.equal(vm.runInContext('formatAge(28.4)',ctx),'28s');assert.equal(vm.runInContext('formatAge(185)',ctx),'3m');
assert.equal(vm.runInContext('formatCount(1)',ctx),'1');assert.equal(vm.runInContext('formatCount(2500)',ctx),'2.5k');
assert.equal(vm.runInContext('formatCount(5320)',ctx),'5.3k');assert.equal(vm.runInContext('formatCount(12000)',ctx),'12k');
vm.runInContext('map=fakeMap;userMarker=fakeUserMarker;',ctx);
const flight={icao24:'abc123',callsign:'SKW6271',country:'United States',lat:42,lon:-85,altitude_ft:9000,speed_kts:200,speed_mph:230,vertical_fpm:500,track:20,dist_nm:50,squawk:'1200'};
ctx.f1=flight;
(async()=>{
 await vm.runInContext('openFlightDrawer(f1)',ctx);await new Promise(r=>setTimeout(r,10));const original=vm.runInContext('trailLine',ctx);assert(original&&original.points.length>=3,'trail history');assert.equal(original.points[0][0],41,'trail origin');
 response={flights:[{...flight,lat:42.01,lon:-84.99,altitude_ft:12000,speed_kts:250,vertical_fpm:-900,track:80}],source_status:'live'};
 await vm.runInContext('loadFlights()',ctx);
 assert.equal(vm.runInContext('selectedFlight.altitude_ft',ctx),12000);
 assert.equal(vm.runInContext('trailLine',ctx),original);assert.equal(original.points[original.points.length-1][0],42.01);
 for(const [id,text] of [['drawer-alt','12,000 FT'],['drawer-vr','-900 feet per minute'],['drawer-track','80°']])assert(document.getElementById(id).innerText.includes(text),id);
 assert(requests.some(u=>u.includes('selected=abc123')));assert(document.getElementById('drawer-spd').innerHTML.includes('250 KTS') && document.getElementById('drawer-spd').innerHTML.includes('(230 MPH)'),'mph subtext');assert(requests.some(u=>u.includes('/api/route')),'route lookup');
 vm.runInContext('startGeolocation()',ctx);const oldDistance=document.getElementById('drawer-dist').innerText;
 gpsCallback({coords:{latitude:43,longitude:-84.5,heading:270}});
 assert.equal(original.points[0][1],-86,'trail origin unchanged by GPS');assert.notEqual(document.getElementById('drawer-dist').innerText,oldDistance);
 ctx.window.screen.orientation.angle=90;
 vm.runInContext("handleOrientation({type:'deviceorientationabsolute',alpha:0});runHeadingLoop();",ctx);
 assert(document.getElementById('compass-status').innerText.includes('90°'));assert(rotor.style.transform.includes('rotate('));
 vm.runInContext("handleOrientation({type:'deviceorientation',alpha:180});runHeadingLoop();",ctx);
 assert(document.getElementById('compass-status').innerText.includes('90°'),'relative event must not overwrite absolute heading');
 vm.runInContext('handleOrientation({webkitCompassHeading:45});runHeadingLoop();',ctx);
 assert(document.getElementById('compass-status').innerText.includes('135°'));
 vm.runInContext('deviceHeadingAt=0;runHeadingLoop();',ctx);
 assert(document.getElementById('compass-status').innerText.includes('270° GPS'));
 response={flights:[],source_status:'live'};await vm.runInContext('loadFlights()',ctx);
 assert(vm.runInContext('trailLine',ctx),'trail held through brief gap');assert.notEqual(document.getElementById('drawer-alt').innerText,'—','values held');
 assert(document.getElementById('drawer-status').innerText.includes('Holding'));
 for(let i=0;i<6;i++)await vm.runInContext('loadFlights()',ctx);
 assert.equal(vm.runInContext('trailLine',ctx),null);assert.equal(document.getElementById('drawer-alt').innerText,'—');
 assert(document.getElementById('drawer-status').innerText.includes('Signal lost'));
 document.getElementById('btn-close-drawer').handlers.click();assert.equal(vm.runInContext('selectedFlight',ctx),null);
 response={flights:[flight],source_status:'live'};await vm.runInContext('loadFlights()',ctx);
 assert.equal(vm.runInContext('trailLine',ctx),null,'closed selection must not reopen');
 console.log('PASS: moving aircraft updates trail and all stats; GPS origin/distance; compass screen offsets and priority; missing/closed selection; header and feet per minute');
})().catch(e=>{console.error(e);process.exitCode=1;});
