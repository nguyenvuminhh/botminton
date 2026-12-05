from schemas.users import Users
from mongoengine import DoesNotExist, MultipleObjectsReturned, get_db
from typing import Optional, List, Sequence, cast
import logging

from config import ADMIN_USER_ID
from utils.user import check_super_admin

logger = logging.getLogger(__name__)


def _remember_chatgpt_opt_out(user):
    # Keep only stable identifiers so old MCP caches stay private after deletion.
    get_db().chatgpt_privacy.update_one(
        {"_id": str(user.telegram_id)},
        {"$addToSet": {"user_ids": str(user.id)}},
        upsert=True,
    )


class UserService:
    """Service class for user CRUD operations"""

    @staticmethod
    def create_user(telegram_id: str, telegram_user_name: Optional[str] = None, full_name: Optional[str] = None) -> Optional[Users]:
        try:
            is_admin = check_super_admin(telegram_id)

            existing_user = UserService.get_user_by_telegram_id(telegram_id)
            if existing_user:
                logger.warning(f"User with telegram_id {telegram_id} already exists")
                return existing_user

            user = Users(
                telegram_id=telegram_id,
                telegram_user_name=telegram_user_name,
                full_name=full_name,
                is_admin=is_admin,
                chatgpt_opt_out=get_db().chatgpt_privacy.find_one({"_id":str(telegram_id)}) is not None
            )
            user.save()
            if user.chatgpt_opt_out:
                _remember_chatgpt_opt_out(user)
            logger.info(f"Created user with telegram_id: {telegram_id}")
            return user

        except Exception as e:
            logger.error(f"Failed to create user with telegram_id {telegram_id}: {e}")
            return None

    @staticmethod
    def get_user_by_telegram_id(telegram_id: str) -> Optional[Users]:
        try:
            user = cast(Users, Users.objects.get(telegram_id=telegram_id))
            logger.debug(f"Found user with telegram_id: {telegram_id}")
            return user

        except DoesNotExist:
            logger.info(f"User with telegram_id {telegram_id} not found")
            return None
        except Exception as e:
            logger.error(f"Error getting user with telegram_id {telegram_id}: {e}")
            return None

    @staticmethod
    def update_user_by_telegram_id(telegram_id: str, **kwargs) -> Optional[Users]:
        try:
            user = cast(Users, Users.objects.get(telegram_id=telegram_id))

            if 'telegram_user_name' in kwargs:
                user.telegram_user_name = kwargs['telegram_user_name']

            if 'full_name' in kwargs:
                user.full_name = kwargs['full_name']

            if 'chatgpt_opt_out' in kwargs:
                user.chatgpt_opt_out = bool(kwargs['chatgpt_opt_out'])

            if 'is_admin' in kwargs:
                user.is_admin = bool(kwargs['is_admin'])

            if check_super_admin(telegram_id):
                user.is_admin = True

            if user.chatgpt_opt_out:
                _remember_chatgpt_opt_out(user)
            user.save()
            if 'chatgpt_opt_out' in kwargs and not user.chatgpt_opt_out:
                get_db().chatgpt_privacy.delete_one({"_id": str(user.telegram_id)})
            logger.info(f"Updated user with telegram_id: {telegram_id}")
            return user

        except DoesNotExist:
            logger.warning(f"Cannot update - user with telegram_id {telegram_id} not found")
            return None
        except Exception as e:
            logger.error(f"Failed to update user with telegram_id {telegram_id}: {e}")
            return None

    @staticmethod
    def delete_user_by_telegram_id(telegram_id: str) -> bool:
        try:
            user = cast(Users, Users.objects.get(telegram_id=telegram_id))
            user.delete()
            logger.info(f"Deleted user with telegram_id: {telegram_id}")
            return True

        except DoesNotExist:
            logger.warning(f"Cannot delete - user with telegram_id {telegram_id} not found")
            return False
        except Exception as e:
            logger.error(f"Failed to delete user with telegram_id {telegram_id}: {e}")
            return False

    @staticmethod
    def list_all_users(limit: int = 100, offset: int = 0) -> List[Users]:
        try:
            users = list(Users.objects.skip(offset).limit(limit))
            logger.debug(f"Listed {len(users)} users")
            return users

        except Exception as e:
            logger.error(f"Failed to list all users: {e}")
            return []

    @staticmethod
    def list_users_by_telegram_ids(telegram_ids: Sequence[str]) -> List[Users]:
        try:
            ids = list(dict.fromkeys(str(tid) for tid in telegram_ids if tid))
            if not ids:
                return []
            users = list(Users.objects(telegram_id__in=ids))
            logger.debug(f"Listed {len(users)} users by telegram IDs")
            return users

        except Exception as e:
            logger.error(f"Failed to list users by telegram IDs: {e}")
            return []

    @staticmethod
    def list_admin_users(limit: int = 100, offset: int = 0) -> List[Users]:
        try:
            users = list(Users.objects(is_admin=True).skip(offset).limit(limit))
            super_admin = UserService.get_user_by_telegram_id(str(ADMIN_USER_ID))
            if super_admin and all(str(user.telegram_id) != str(super_admin.telegram_id) for user in users):
                users.insert(0, super_admin)
            users.sort(
                key=lambda user: (
                    not check_super_admin(str(user.telegram_id)),
                    (user.full_name or user.telegram_user_name or user.telegram_id or "").lower(),
                )
            )
            logger.debug(f"Listed {len(users)} admin users")
            return users

        except Exception as e:
            logger.error(f"Failed to list admin users: {e}")
            return []

    @staticmethod
    def get_user_by_username(username: str) -> Optional[Users]:
        """Look up a user by telegram_user_name (case-insensitive, strips leading @)."""
        try:
            clean = username.lstrip("@")
            return cast(Users, Users.objects.get(telegram_user_name__iexact=clean))
        except DoesNotExist:
            logger.info(f"User with username '{username}' not found")
            return None
        except MultipleObjectsReturned:
            logger.warning(f"Multiple users found with name '{username}'")
            return None
        except Exception as e:
            logger.error(f"Error getting user by username '{username}': {e}")
            return None

# ------------------------
# ✅ Convenience functions
# ------------------------

def create_user(telegram_id: str, telegram_user_name: Optional[str] = None, full_name: Optional[str] = None) -> Optional[Users]:
    return UserService.create_user(telegram_id, telegram_user_name, full_name)

def get_user(telegram_id: str) -> Optional[Users]:
    return UserService.get_user_by_telegram_id(telegram_id)

def get_user_by_username(username: str) -> Optional[Users]:
    return UserService.get_user_by_username(username)

def update_user(telegram_id: str, **kwargs) -> Optional[Users]:
    return UserService.update_user_by_telegram_id(telegram_id, **kwargs)

def delete_user(telegram_id: str) -> bool:
    return UserService.delete_user_by_telegram_id(telegram_id)

def list_all_users(limit: int = 100, offset: int = 0) -> List[Users]:
    return UserService.list_all_users(limit, offset)

def list_users_by_telegram_ids(telegram_ids: Sequence[str]) -> List[Users]:
    return UserService.list_users_by_telegram_ids(telegram_ids)

def list_admin_users(limit: int = 100, offset: int = 0) -> List[Users]:
    return UserService.list_admin_users(limit, offset)
