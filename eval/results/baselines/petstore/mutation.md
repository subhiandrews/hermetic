# Fault recall: petstore3

Seed 2; cost 0 (no model call). Mutants are response mutations through a proxy; see eval/README.md for what a kill means and its limits.

**Fault recall: 41/50 = 82.0%** (10 not exercised and 0 errored, both left out).

## Control

- Control runs: 3; tests seen: 145
- Passing in every run (can kill): 97
- Failing in every run (subtracted): 47
- Flaky (left out of kill decisions): 0
- Baseline failures: test_add_pet_minimal_required_fields, test_add_pet_missing_name, test_add_pet_missing_photo_urls, test_add_pet_without_credentials, test_create_users_with_list_success, test_delete_nonexistent_order, test_delete_order_twice_returns_not_found, test_delete_pet_without_credentials, test_delete_nonexistent_user, test_delete_user_invalid_username, test_delete_user_twice_second_not_found, test_find_pets_by_status_requires_credentials, test_find_pets_by_tags_requires_credentials, test_get_inventory_without_credentials_refused, test_get_pet_by_id_without_credentials, test_security_auth_junk_credential_1_is_refused, test_security_auth_no_credential_is_refused, test_security_auth_junk_credential_1_is_refused, test_security_auth_no_credential_is_refused, test_security_auth_junk_credential_1_is_refused

## Sanity

- PASS: all_500 killed

## By operator

| operator | killed | survived | not exercised | errored | recall |
| --- | --- | --- | --- | --- | --- |
| drop_field | 3 | 0 | 1 | 0 | 100.0% |
| empty_body | 6 | 0 | 1 | 0 | 100.0% |
| flip_status | 16 | 2 | 0 | 0 | 88.9% |
| remove_auth_check | 0 | 0 | 3 | 0 | n/a |
| retype_field | 4 | 2 | 3 | 0 | 66.7% |
| server_error | 10 | 0 | 1 | 0 | 100.0% |
| wrong_content_type | 2 | 5 | 1 | 0 | 28.6% |

## By operation

| operation | killed | survived | not exercised | errored | recall |
| --- | --- | --- | --- | --- | --- |
| addPet | 3 | 1 | 0 | 0 | 75.0% |
| createUser | 3 | 0 | 0 | 0 | 100.0% |
| createUsersWithListInput | 1 | 2 | 0 | 0 | 33.3% |
| deleteOrder | 2 | 0 | 0 | 0 | 100.0% |
| deletePet | 2 | 0 | 0 | 0 | 100.0% |
| deleteUser | 1 | 0 | 0 | 0 | 100.0% |
| findPetsByStatus | 4 | 0 | 1 | 0 | 100.0% |
| findPetsByTags | 3 | 1 | 1 | 0 | 75.0% |
| getInventory | 2 | 0 | 0 | 0 | 100.0% |
| getOrderById | 2 | 1 | 0 | 0 | 66.7% |
| getPetById | 3 | 0 | 0 | 0 | 100.0% |
| getUserByName | 4 | 0 | 0 | 0 | 100.0% |
| loginUser | 2 | 1 | 0 | 0 | 66.7% |
| logoutUser | 1 | 0 | 0 | 0 | 100.0% |
| placeOrder | 2 | 1 | 0 | 0 | 66.7% |
| updatePet | 0 | 1 | 4 | 0 | 0.0% |
| updatePetWithForm | 4 | 0 | 0 | 0 | 100.0% |
| updateUser | 2 | 0 | 0 | 0 | 100.0% |
| uploadFile | 0 | 1 | 4 | 0 | 0.0% |

## Survivors

- addPet / wrong_content_type {}: changed 14 response(s)
- createUsersWithListInput / retype_field {"field": "firstName"}: changed 3 response(s)
- createUsersWithListInput / retype_field {"field": "lastName"}: changed 3 response(s)
- findPetsByTags / wrong_content_type {}: changed 7 response(s)
- getOrderById / wrong_content_type {}: changed 1 response(s)
- loginUser / wrong_content_type {}: changed 7 response(s)
- placeOrder / wrong_content_type {}: changed 10 response(s)
- updatePet / flip_status {"status": 400}: changed 5 response(s)
- uploadFile / flip_status {"status": 404}: changed 3 response(s)

A survivor can be an equivalent mutant: the suite is not necessarily at fault.
