"""
duration_text.py - one piece of page JavaScript shared by the Live and Routes tabs, so a length of time
reads the same on both: "3 days, 9 hours and 29 minutes" (feed age) and "5 months, 20 days and 23 hours"
(how long a feed has been down). Zero parts are left out; a month is 30 days.

Both pages carry the marker __DURATION_JS__ and fill it in with DURATION_JS.
"""

DURATION_JS = r"""
function durPlural(n, w){ return n + ' ' + w + (n === 1 ? '' : 's'); }
function durJoin(p){ return p.length < 2 ? (p[0] || '') : p.slice(0, -1).join(', ') + ' and ' + p[p.length - 1]; }
function minutesText(mins){
  mins = Math.max(0, Math.round(mins)); if (mins < 1) return 'less than a minute';
  var d = Math.floor(mins / 1440), h = Math.floor(mins % 1440 / 60), m = mins % 60, p = [];
  if (d) p.push(durPlural(d, 'day')); if (h) p.push(durPlural(h, 'hour')); if (m) p.push(durPlural(m, 'minute'));
  return durJoin(p);
}
function hoursText(hours){
  hours = Math.max(0, Math.floor(hours)); if (hours < 1) return 'less than an hour';
  var mo = Math.floor(hours / 720), d = Math.floor(hours % 720 / 24), h = hours % 24, p = [];
  if (mo) p.push(durPlural(mo, 'month')); if (d) p.push(durPlural(d, 'day')); if (h) p.push(durPlural(h, 'hour'));
  return durJoin(p);
}
"""
