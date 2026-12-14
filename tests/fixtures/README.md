Real responses captured 2026-12-14 from www.homedepot.com.mx (public catalog API, anonymous, no cookies),
trimmed for size (attribute lists, image lists and descriptions shortened; field names and value formats untouched).

- search_taladro_8772.json: /search/resources/api/v2/products profileName=HCL_V2_findProductsBySearchTermWithPrice,
  searchTerm=taladro, store 8772 Zapopan Acueducto (stLocId 12618, market 60), limit=4.
- products_154152_246787_8772.json: same endpoint with partNumber=154152&partNumber=246787 (no profile) = detail view.
- empty.json: search "zzqxwvkjqq" and unknown partNumber 999999999 (both return total 0).
- stores_byids_sample.json: /wcs/resources/store/10351/storelocator/byStoreIds (PRO_StoreHours removed).
- store_ids_sample.json: /wcs/resources/store/10351/hdm/physicalStore/ids (3 retail stores + 1 dropship supplier id).
- categories_sample.json: /search/resources/api/v2/categories?depthAndLimit=-1,-1 (2 of 24 top categories, pruned).
