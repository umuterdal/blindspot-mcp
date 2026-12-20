local pricing = require('pricing')
local function total()
  return pricing.rate(1)
end
return total
